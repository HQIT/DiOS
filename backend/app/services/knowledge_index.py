"""Managed index operations. The configured Provider owns immutable candidate storage."""
from typing import Protocol

from sqlalchemy import select

from app.runtime.database import RuntimeErrorCode
from app.runtime.knowledge_schema import sources
from app.runtime.object_schema import heads
from app.runtime.objects import validate_ref
from app.runtime.schema import events
from app.runtime.store import digest, identifier
from app.runtime.tool_schema import invocations

CONTRACT = 'dios.knowledge-index/v1'
PUBLISHED = 'knowledge.index.published'


class IndexBackend(Protocol):
    """Internal Provider extension. All writes participate in the caller's transaction."""
    async def resolve(self, ref: dict) -> dict:
        """Return an approved source + profile (version = profile digest) for this principal."""
        ...

    async def reserve(self, c, target, ticket):
        """Atomically record ticket and snapshot the active generation, without switching it."""
        ...

    async def head(self, c, target) -> tuple[str, str | None, str | None]:
        """Latest ticket, generation at reservation, active generation."""
        ...

    async def verification(self, c, reference) -> dict:
        """Read trusted verification evidence, never tool-supplied assertions."""
        ...

    async def activate(self, c, target, generation):
        """Switch the local query pointer inside c. No remote writes."""
        ...


def require(ok, code='KNOWLEDGE_VIEW_CHANGED'):
    if not ok:
        raise RuntimeErrorCode(code)


def binding(run, principal):
    data = run['input']
    value = data.get('transport_binding') or {}
    owner = data.get('principal')
    require(principal and owner and all(principal[k] == owner[k] for k in ('issuer','id','scope','subject','actor'))
            and data.get('work_authorization_ref') and isinstance(value, dict)
            and value.get('contract') == CONTRACT, 'NOT_FOUND')
    return value


async def publication(c, run_id):
    return (await c.execute(select(events.c.payload).where(
        events.c.run_id == run_id, events.c.type == PUBLISHED))).scalar_one_or_none()


async def phase(c, run):
    if run['state'] == 'cancelled':
        return dict(state='cancelled')
    call = (await c.execute(select(invocations.c.state, invocations.c.reason).where(
        invocations.c.run_id == run['id'], invocations.c.attempt_id == run['attempt_id'],
        invocations.c.permission['action'].as_string() == 'knowledge.index.build'
    ).order_by(invocations.c.created_at.desc()).limit(1))).first() if run['attempt_id'] else None
    if run['state'] == 'reconciliation_required' or (call and call.state == 'result_unknown'):
        return dict(state='result_unknown')
    if run['state'] in ('failed', 'succeeded'):
        if call and call.state == 'denied':
            return dict(state='failed', failure=dict(stage='approval', code='APPROVAL_DENIED'))
        if run['state'] == 'succeeded':
            return dict(state='failed', failure=dict(stage='publish', code='PUBLICATION_MISSING'))
        return dict(state='failed', failure=dict(stage='build' if call else 'dispatch',
                                                 code=(call.reason if call and call.state == 'failed' else None) or 'RUN_FAILED'))
    if run['cancel_requested']:
        return dict(state='cancel_requested')
    if call and call.state == 'awaiting_approval':
        return dict(state='awaiting_approval')
    if run['state'] == 'executing' and run['attempt_id']:
        return dict(state='building')
    return dict(state='queued' if run['state'] in ('queued','retry_wait') else 'result_unknown')


class IndexJobs:
    def __init__(self, provider):
        self.provider = provider
        self.s = provider.console
        self.backend: IndexBackend = getattr(provider, 'index_backend', None)
        require(self.s.principal, 'AUTH_PRINCIPAL_REQUIRED')

    async def resolve(self, ref, *, for_search=False):
        require(self.backend, 'KNOWLEDGE_INDEX_UNAVAILABLE')
        validate_ref(ref)
        require(ref['kind'] in ('file', 'artifact'))
        value = await self.provider.reader.get(ref)
        await self.provider.reader.authorize(value, 'object.download')
        target = await self.backend.resolve(ref)
        require(target and target['object_ref'] == ref, 'KNOWLEDGE_INDEX_UNAVAILABLE')
        profile = target['profile_ref']
        identifier(profile['id'])
        identifier(profile['version'])
        # An already published generation needs read access, not index submission rights.
        profiles = await self.s._registrations(action='run.read') if for_search else await self.s._registrations()
        registered = next((r for r in profiles if r['view']['id'] == profile['id']), None)
        require(registered and registered['view']['profile_digest'] == profile['version']
                and registered['view']['governance'] == 'e2ag' and registered['contract']['dynamic_inputs']
                and self.s.profile_allowed(profile['id'], 'run.read'), 'KNOWLEDGE_INDEX_UNAVAILABLE')
        source = await self.provider.source(target['source_id'])
        require(source['object_ref'] == ref and source['revision'] == target['source_revision'])
        return target

    async def guard(self, c, target):
        ref = target['object_ref']
        row = (await c.execute(select(sources).where(*self.provider.where(target['source_id'])))).mappings().first()
        require(row and row['state'] == 'active' and row['revision'] == target['source_revision']
                and row['object_ref'] == ref and (row['expires_at'] is None or row['expires_at'] > await self.s.db.now(c)))
        if ref['kind'] == 'file':
            require(await c.scalar(select(heads.c.version).where(
                heads.c.scope == self.s.scope, heads.c.id == ref['id'])) == ref['version'])
        for action in ('object.read', 'object.download'):
            await self.provider.reader.policies.check(ref, self.s.principal, action, connection=c)

    async def submit(self, target, key):
        identifier(key)
        validate_ref(target['object_ref'])
        require(key.strip() and target == await self.resolve(target['object_ref']), 'INVALID_INDEX_TARGET')
        profile = target['profile_ref']
        ticket = digest([self.s.principal['issuer'], self.s.principal['id'], key])

        async def reserve(c):
            await self.guard(c, target)
            await self.backend.reserve(c, target, ticket)

        result = await self.s.submit(profile['id'], None, 'Build knowledge index', 'index-' + ticket,
            input_payload=dict(id=ticket, name='knowledge-index', target=target),
            expected_profile_digest=profile['version'], admission_guard=reserve,
            transport_binding=dict(contract=CONTRACT, target=target, ticket=ticket))
        return await self.status(result['id'])

    async def status(self, operation_id, *, cancel_version=None):
        s = self.s
        run = await s.authorize(operation_id, 'run.read')
        target = binding(run, s.principal)['target']
        source = await self.provider.source(target['source_id'])
        require(source['object_ref'] == target['object_ref'] and source['revision'] == target['source_revision'])
        async with s.db.read(s.scope) as c:
            run = await s.store._run(c, operation_id)
            saved = await publication(c, operation_id)
            info = saved['detail'] if saved else await phase(c, run)
            result = dict(operation_id=operation_id, run_id=operation_id, version=run['version'],
                          target=target, observed_at=await s.db.now(c), **info)
            if run['attempt_id'] and not saved:
                result['attempt_id'] = run['attempt_id']
        if cancel_version is None:
            return result
        require(not saved and cancel_version == result['version'], 'VERSION_CONFLICT')
        await s.store.cancel(operation_id, cancel_version, access_guard=lambda r: s.check_access(r, 'run.cancel'))
        return await self.status(operation_id)

    async def publish_verified(self, gate, operation_id, version, invocation_id, generation, verification_ref):
        """Internal completion hook only. No HTTP route, SDK method or agent tool."""
        for value in (generation, verification_ref):
            identifier(value)
        s = self.s
        require(gate.store.db is s.db and gate.store.scope == s.scope)
        run = await s.authorize(operation_id, 'run.read')
        target = binding(run, s.principal)['target']
        async with s.db.read(s.scope) as c:
            tool_id = (await gate._row(c, operation_id, invocation_id))['tool_id']
        current, reg = await gate._configuration(operation_id, tool_id)
        require(target == await self.resolve(target['object_ref']))
        value = await self.provider.reader.prepare(target['object_ref'])
        async with s.db.transaction(s.scope) as c:
            run = await s.store._run(c, operation_id)
            saved = await publication(c, operation_id)
            if saved:
                receipt = saved['detail']['receipt']
                require((receipt['invocation_id'], receipt['generation_id'], receipt['verification_ref'])
                        == (invocation_id, generation, verification_ref), 'VERSION_CONFLICT')
                return receipt
            require(run['version'] == version and run['state'] == 'executing' and not run['cancel_requested']
                    and not run['revoked'], 'VERSION_CONFLICT')
            item = await gate._row(c, operation_id, invocation_id)
            require(item['attempt_id'] == run['attempt_id'] and item['state'] == 'succeeded'
                    and item['approval_state'] == ('consumed' if reg['approval_required'] else 'not_required')
                    and reg['permission']['action'] == 'knowledge.index.build'
                    and item['arguments'] == {'target': target}, 'TOOL_BINDING_CHANGED')
            ticket, expected, active = await self.backend.head(c, target)
            require(ticket == binding(run, s.principal)['ticket'] and active == expected and generation != active)
            proof = await self.backend.verification(c, verification_ref)
            require(isinstance(proof, dict) and proof.get('complete') is True and proof.get('queryable') is True
                    and proof == dict(target=target, digest=value['descriptor']['digest'],
                                  attempt_id=item['attempt_id'], invocation_id=invocation_id,
                                  generation_id=generation, complete=True, queryable=True),
                    'INVALID_INDEX_VERIFICATION')
            # Reuse live Work, lease, session, approval and delegation checks for both actions.
            await gate._recheck(c, item, current, reg, await s.db.now(c))
            publish = dict(reg, permission=dict(reg['permission'], action='knowledge.index.publish'))
            await gate._evaluate_policy(c, invocation_id, item['binding'], publish, item['arguments'])
            _, deadline = await gate._binding(c, operation_id, item['attempt_id'], item['binding']['session_id'],
                                current, publish, await s.db.now(c))
            await self.guard(c, target)
            now = await s.db.now(c)
            require(min(item['expires_at'], deadline) > now, 'TOOL_AUTHORIZATION_EXPIRED')
            receipt = dict(invocation_id=invocation_id, generation_id=generation,
                           verification_ref=verification_ref, published_at=now)
            await self.backend.activate(c, target, generation)
            await s.store._event(c, run, PUBLISHED, dict(state='published', receipt=receipt,
                                 attempt_id=item['attempt_id']), now)
            return receipt
