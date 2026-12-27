"""Synchronous HTTPS task API client. Transport failures never imply task death."""
import hashlib
import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, quote, urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler
from .protocol import WorkloadError, encoded

class ApiError(WorkloadError):
    def __init__(self, code, status):
        self.status = status
        super().__init__(code)

class TransportError(WorkloadError):
    def __init__(self, *, ambiguous=False, idempotency_key=None):
        self.ambiguous = ambiguous
        self.idempotency_key = idempotency_key
        super().__init__('TASK_TRANSPORT_UNAVAILABLE')

class ContractMismatch(WorkloadError):
    def __init__(self, *, ambiguous=False, idempotency_key=None):
        self.ambiguous, self.idempotency_key = ambiguous, idempotency_key
        super().__init__('RUNTIME_CONTRACT_UNSUPPORTED')

class ObservationTimeout(WorkloadError):
    def __init__(self, run_id, last_observation):
        self.run_id, self.last_observation = run_id, last_observation
        super().__init__('TASK_OBSERVATION_TIMEOUT')

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

class TaskClient:
    def __init__(self, base_url, token, *, timeout=30, max_bytes=16*1024*1024, required_contract=None):
        u = urlsplit(base_url)
        local = u.hostname in {'localhost', '127.0.0.1', '::1'}
        if (u.scheme not in {'http', 'https'} or not u.hostname or u.username or u.password
                or u.query or u.fragment or (u.scheme == 'http' and not local)):
            raise ValueError('Use HTTPS, or HTTP on a loopback development endpoint')
        if not isinstance(token, str) or not token or any(c in token for c in '\r\n'):
            raise ValueError('A nonempty access token is required')
        if not 0 < timeout <= 300 or not 1024 <= max_bytes <= 128*1024*1024:
            raise ValueError('Invalid request limits')
        if required_contract not in (None, '1'): raise ValueError('Unsupported runtime contract')
        self.required_contract = required_contract
        self._contract_verified = False
        self.base_url = base_url.rstrip('/') + '/api/os/runtime'
        self._token, self.timeout, self.max_bytes = token, timeout, max_bytes
        self._opener = build_opener(ProxyHandler({}) if local else ProxyHandler(), _NoRedirect())

    def runtime_contract(self):
        return self._request('/contracts')

    def applications(self):
        return self._request('/applications')

    def application_compatibility(self, revision_ref, *, contract=None):
        return self._request('/applications/compatibility',method='POST',
            body={'revision_ref':revision_ref, **({'contract':contract} if contract is not None else {})})

    def diagnostic_export(self, run_id):
        return self._request('/runs/'+quote(run_id,safe='')+'/diagnostic-export',raw=True)

    def package_catalog(self, *, q='', kind='', version='', admission='', after='', limit=50):
        return self._request('/packages?'+urlencode(dict(q=q,kind=kind,version=version,admission=admission,after=after,limit=limit)))

    def package_detail(self, digest):
        return self._request('/packages/'+quote(digest,safe=''))

    def package_releases(self, digest, *, after='', limit=50):
        return self._request('/packages/'+quote(digest,safe='')+'/releases?'+urlencode(dict(after=after,limit=limit)))

    def knowledge_capabilities(self):
        return self._request('/knowledge/capabilities')

    def knowledge_index_target(self, object_ref):
        return self._request('/knowledge/index-target', method='POST', body=object_ref)

    def submit_knowledge_index(self, target, *, idempotency_key):
        return self._request('/knowledge/index-jobs', method='POST',
                             body=dict(target=target, idempotency_key=idempotency_key))

    def knowledge_index_status(self, operation_id):
        return self._request('/knowledge/index-jobs/'+quote(operation_id, safe=''))

    def cancel_knowledge_index(self, operation_id, *, expected_version):
        return self._request('/knowledge/index-jobs/'+quote(operation_id, safe='')+'/cancel', method='POST',
                             body=dict(operation_id=operation_id, expected_version=expected_version))

    def knowledge_source(self, source_id):
        return self._request('/knowledge/sources/'+quote(source_id,safe=''))

    def search_knowledge(self, query, *, limit=3):
        return self._request('/knowledge/search', method='POST', body={'query':query,'limit':limit})

    def knowledge_excerpts(self, object_ref, snapshot_id, selectors):
        result = self._request('/knowledge/excerpts', method='POST',
                               body=dict(object_ref=object_ref, snapshot_id=snapshot_id, selectors=selectors))
        excerpts = result.get('excerpts')
        if (set(result) != {'object_ref', 'snapshot_id', 'excerpts'} or result['object_ref'] != object_ref
                or result['snapshot_id'] != snapshot_id or not isinstance(excerpts, list)
                or len(excerpts) != len(selectors)
                or any(not isinstance(text, str) or len(text) != selector['end'] - selector['start']
                       for text, selector in zip(excerpts, selectors))):
            raise WorkloadError('TASK_RESPONSE_INVALID')
        return excerpts

    def replace_knowledge_source(self, source_id, object_ref, provenance, *, expected_revision, idempotency_key, expires_at=None):
        return self._request('/knowledge/sources/'+quote(source_id,safe=''),method='PUT',
            body={'expected_revision':expected_revision,'idempotency_key':idempotency_key,'state':'active',
                  'object_ref':object_ref,'provenance':provenance,'expires_at':expires_at})

    def delete_knowledge_source(self, source_id, *, expected_revision, idempotency_key):
        return self._request('/knowledge/sources/'+quote(source_id,safe=''),method='PUT',
            body={'expected_revision':expected_revision,'idempotency_key':idempotency_key,'state':'deleted'})

    def object_version(self, kind, object_id, version=1):
        return self._request('/objects/'+quote(kind,safe='')+'/'+quote(object_id,safe='')+'/versions/'+str(version))

    def object_versions(self, kind, object_id, *, after=0, limit=50):
        return self._request('/objects/'+quote(kind,safe='')+'/'+quote(object_id,safe='')+'/versions?'+urlencode({'after':after,'limit':limit}))

    def object_policy(self, kind, object_id, version=1):
        return self._request('/objects/'+quote(kind,safe='')+'/'+quote(object_id,safe='')+'/versions/'+str(version)+'/policy')

    def object_lifecycle(self, kind, object_id, version=1):
        return self._request('/objects/'+quote(kind,safe='')+'/'+quote(object_id,safe='')+'/versions/'+str(version)+'/lifecycle')

    def retain_object(self, kind, object_id, *, version=1, expected_revision, idempotency_key, retain_until=0, expires_at=None):
        return self._request('/objects/'+quote(kind,safe='')+'/'+quote(object_id,safe='')+'/versions/'+str(version)+'/retention',
            method='PUT',body={'expected_revision':expected_revision,'idempotency_key':idempotency_key,'retain_until':retain_until,'expires_at':expires_at})

    def delete_object(self, kind, object_id, *, version=1, expected_revision, idempotency_key, reason):
        return self._request('/objects/'+quote(kind,safe='')+'/'+quote(object_id,safe='')+'/versions/'+str(version)+'/delete',
            method='POST',body={'expected_revision':expected_revision,'idempotency_key':idempotency_key,'reason':reason})

    def set_object_policy(self, kind, object_id, grants, *, version=1, expected_revision, idempotency_key):
        return self._request('/objects/'+quote(kind,safe='')+'/'+quote(object_id,safe='')+'/versions/'+str(version)+'/policy',
            method='PUT',body={'grants':grants,'expected_revision':expected_revision,'idempotency_key':idempotency_key})

    def download_object(self, kind, object_id, version=1):
        descriptor=self.object_version(kind,object_id,version)['descriptor']
        if descriptor is None:raise WorkloadError('OBJECT_CONTENT_UNAVAILABLE')
        if descriptor['size']>self.max_bytes:raise WorkloadError('TASK_RESPONSE_TOO_LARGE')
        value=self._request('/objects/'+quote(kind,safe='')+'/'+quote(object_id,safe='')+'/versions/'+str(version)+'/download',raw=True)
        if len(value)!=descriptor['size'] or 'sha256:'+hashlib.sha256(value).hexdigest()!=descriptor['digest']:
            raise WorkloadError('ARTIFACT_DIGEST_MISMATCH')
        return value

    def publish_file(self, data, *, idempotency_key, object_id=None, expected_version=0, media_type='application/octet-stream'):
        """Publish up to 1 MiB using an operator or explicitly enabled publisher.

        A scoped publisher receives an exact-version read/download grant only
        for itself. Reuse the same key on uncertain transport outcomes.
        """
        import base64
        if not isinstance(data,bytes) or len(data)>1024*1024:raise ValueError('File must be at most 1 MiB of bytes')
        return self._request('/objects/files',method='POST',body={'content_base64':base64.b64encode(data).decode('ascii'),
            'idempotency_key':idempotency_key,'object_id':object_id,'expected_version':expected_version,'media_type':media_type})

    def file_publication(self, *, idempotency_key):
        """Read a receipt as the original publisher. Blockers are a snapshot."""
        return self._request('/objects/files/publication', method='POST',
                             body={'idempotency_key': idempotency_key})

    def delete_file_publication(self, object_id, *, version, publisher_id, publication_key,
                                external_references_clear, expected_revision, idempotency_key, reason):
        """Operator-only conditional tombstone after external reference checks."""
        return self._request('/objects/files/'+quote(object_id,safe='')+'/versions/'+str(version)+'/delete-publication',
            method='POST', body=dict(publisher_id=publisher_id, publication_key=publication_key,
            external_references_clear=external_references_clear, expected_revision=expected_revision,
            idempotency_key=idempotency_key, reason=reason))

    def link_objects(self, source, relation, target):
        return self._request('/objects/relations',method='POST',body={'source':source,'relation':relation,'target':target})

    def object_relations(self, kind, object_id, version=1, *, after='', limit=50):
        return self._request('/objects/'+quote(kind,safe='')+'/'+quote(object_id,safe='')+'/versions/'+str(version)+'/relations?'+urlencode({'after':after,'limit':limit}))

    def _request(self, suffix, *, method='GET', body=None, raw=False, timeout=None):
        if self.required_contract is not None and method != 'GET' and not self._contract_verified:
            contract = self.runtime_contract()
            if contract.get('contract_version') != self.required_contract:
                raise ContractMismatch()
            self._contract_verified = True
        headers = {'Authorization': 'Bearer ' + self._token, 'Accept': 'application/json'}
        if self.required_contract is not None: headers['X-DiOS-Runtime-Contract'] = self.required_contract
        data = encoded(body) if body is not None else None
        if data is not None: headers['Content-Type'] = 'application/json'
        request = Request(self.base_url + suffix, data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=timeout or self.timeout) as response:
                if self.required_contract is not None and response.headers.get('X-DiOS-Runtime-Contract') != self.required_contract:
                    raise ContractMismatch(ambiguous=method!='GET', idempotency_key=(body or {}).get('idempotency_key'))
                value = response.read(self.max_bytes + 1)
                if len(value) > self.max_bytes: raise WorkloadError('TASK_RESPONSE_TOO_LARGE')
        except HTTPError as exc:
            code = 'HTTP_ERROR'
            try:
                detail = json.loads(exc.read(4096)).get('detail')
                if isinstance(detail, str) and re.fullmatch(r'[A-Z0-9_]{1,100}', detail): code = detail
            except (ValueError, TypeError, AttributeError): pass
            finally: exc.close()
            raise ApiError(code, exc.code) from None
        except (URLError, OSError, TimeoutError):
            raise TransportError(ambiguous=method!='GET',
                                 idempotency_key=(body or {}).get('idempotency_key')) from None
        if raw: return value
        try:
            result = json.loads(value.decode('utf-8'))
            if not isinstance(result, dict): raise ValueError()
            return result
        except (ValueError, UnicodeError):
            raise WorkloadError('TASK_RESPONSE_INVALID') from None

    def principal_policy(self, principal_id):
        return self._request('/principals/'+quote(principal_id,safe=''))

    def set_principal_enabled(self, principal_id, enabled, *, expected_revision, expected_scope, expected_issuer, idempotency_key):
        if type(enabled) is not bool or type(expected_revision) is not int or expected_revision<1:
            raise ValueError('Expected boolean enabled and positive revision')
        contract=self.runtime_contract()
        if contract.get('interfaces',{}).get('principal-lifecycle')!='1.0':raise ContractMismatch()
        try:
            return self._request('/principals/'+quote(principal_id,safe='')+'/enabled',method='PUT',body=dict(
                enabled=enabled,expected_revision=expected_revision,expected_scope=expected_scope,
                expected_issuer=expected_issuer,idempotency_key=idempotency_key))
        except ApiError as exc:
            # The catalog can be published before the receipt commits.
            if exc.status == 503:
                exc.ambiguous = True
                exc.idempotency_key = idempotency_key
            raise

    def identity(self): return self._request('/identity')
    def issue_delegation(self, parent_ref, profile_id, actor, permissions, expires_at, *, idempotency_key, parent_run_id=None):
        if not isinstance(idempotency_key,str) or not idempotency_key:
            raise ValueError('Supply a stable idempotency key for delegation issuance')
        return self._request('/delegations',method='POST',body=dict(parent_ref=parent_ref,
            profile_id=profile_id,actor=actor,permissions=permissions,expires_at=expires_at,idempotency_key=idempotency_key,
            **({'parent_run_id':parent_run_id} if parent_run_id is not None else {})))
    def delegation(self, reference):
        return self._request('/delegations/'+quote(reference,safe=''))
    def revoke_delegation(self, reference, *, expected_version):
        return self._request('/delegations/'+quote(reference,safe='')+'/revoke',method='POST',body={'expected_version':expected_version})
    def profiles(self): return self._request('/profiles')['items']
    def inputs(self): return self._request('/samples')['items']
    def submit(self, profile_id, input_id, goal, *, idempotency_key, delegation_ref=None, parent_run_id=None, expected_profile_digest=None):
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ValueError('Supply a stable idempotency key for the logical task')
        return self._request('/runs', method='POST', body=dict(profile_id=profile_id,
            sample_id=input_id, goal=goal, idempotency_key=idempotency_key,
            **({'expected_profile_digest':expected_profile_digest} if expected_profile_digest is not None else {}),
            **({'delegation_ref':delegation_ref} if delegation_ref is not None else {}),
            **({'parent_run_id':parent_run_id} if parent_run_id is not None else {})))
    def submit_input(self, profile_id, input_payload, goal, *, idempotency_key, delegation_ref=None, parent_run_id=None, expected_profile_digest=None):
        if not isinstance(idempotency_key,str) or not idempotency_key:
            raise ValueError('Supply a stable idempotency key for the logical task')
        return self._request('/runs',method='POST',body=dict(profile_id=profile_id,
            input_payload=input_payload,goal=goal,idempotency_key=idempotency_key,
            **({'expected_profile_digest':expected_profile_digest} if expected_profile_digest is not None else {}),
            **({'delegation_ref':delegation_ref} if delegation_ref is not None else {}),
            **({'parent_run_id':parent_run_id} if parent_run_id is not None else {})))
    def get(self, run_id, *, timeout=None):
        return self._request('/runs/'+quote(run_id,safe=''), timeout=timeout)
    def evidence(self, run_id, *, section='attempts', limit=50, cursor=None):
        return self._request('/runs/'+quote(run_id,safe='')+'/evidence?'+urlencode(dict(section=section,limit=limit,**({'cursor':cursor} if cursor else {}))))
    def list(self, *, limit=30, cursor=None):
        return self._request('/runs?'+urlencode(dict(limit=limit, **({'cursor':cursor} if cursor else {}))))
    def tools(self, run_id):
        return self._request('/runs/'+quote(run_id,safe='')+'/tools')
    def tool(self, run_id, invocation_id):
        return self._request('/runs/'+quote(run_id,safe='')+'/tools/'+quote(invocation_id,safe=''))
    def cancel(self, run_id, *, expected_version):
        return self._request('/runs/'+quote(run_id,safe='')+'/cancel', method='POST',
                             body={'expected_version':expected_version})
    def wait(self, run_id, *, timeout=300, interval=1):
        if timeout <= 0 or not 0 < interval <= 60: raise ValueError('Invalid observation limits')
        deadline, last = time.monotonic()+timeout, None
        while time.monotonic() < deadline:
            try:
                last = self.get(run_id, timeout=min(self.timeout,max(.001,deadline-time.monotonic())))
                if last.get('state') in {'succeeded','failed','cancelled'}: return last
            except TransportError: pass
            time.sleep(min(interval,max(0,deadline-time.monotonic())))
        raise ObservationTimeout(run_id,last)
    def artifact(self, run_id, artifact_id):
        detail = self.get(run_id)
        record = next((a for a in detail.get('artifacts',[]) if a['id']==artifact_id),None)
        if record is None: raise WorkloadError('ARTIFACT_NOT_FOUND')
        if record['size'] > self.max_bytes: raise WorkloadError('TASK_RESPONSE_TOO_LARGE')
        value = self._request('/runs/'+quote(run_id,safe='')+'/artifacts/'+quote(artifact_id,safe='')+'/download',raw=True)
        if len(value)!=record['size'] or hashlib.sha256(value).hexdigest()!=record['digest']:
            raise WorkloadError('ARTIFACT_DIGEST_MISMATCH')
        return value
