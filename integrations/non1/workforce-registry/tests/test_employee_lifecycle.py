"""Lifecycle regressions through real No.N1 / DiOS authorization endpoints."""
import asyncio
import copy
import hashlib
import json
import os
import secrets
import unittest
from pathlib import Path
from unittest.mock import patch
import test_management as fixtures
from test_management import RuntimeAPI
from test_registry import sample
from app.runtime.worker import Worker,read_profile
from app.runtime.docker_adapter import DockerRuntimeAdapter
from app.runtime.authorization import WorkAuthorizationContext
from app.runtime.database import RuntimeErrorCode

class EmployeeLifecycleTests(unittest.IsolatedAsyncioTestCase):
    save=fixtures.ManagementTests.save
    headers_for=fixtures.ManagementTests.headers_for
    finish=fixtures.ManagementTests.finish
    asyncSetUp=fixtures.ManagementTests.asyncSetUp
    asyncTearDown=fixtures.ManagementTests.asyncTearDown
    make_app=fixtures.ManagementTests.make_app
    request=fixtures.ManagementTests.request
    trial=fixtures.ManagementTests.trial

    async def create(self):
        d=await self.request('/departments',dict(name='Engineering'))
        e=await self.request('/employees',dict(key='no-human',name='Java developer',department_id=d['id'],template='assistant',account='a'))
        return e,d

    async def test_no_owner_edit_stop_reactivate_and_archive_preserve_history(self):
        self.config['templates']['assistant'].pop('owner')
        e,d=await self.create();self.assertEqual((await self.request('/state'))['members'],[])
        trial=await self.trial(e);await self.finish()
        active=await self.request('/employees/'+e['id']+'/publish',dict(expected_version=1))
        edited=await self.request('/employees/'+e['id'],dict(name='Java developer II',role='Developer',responsibilities='Review Java code',expected_version=active['version']),method='PUT')
        self.assertEqual(edited['active'],1);self.assertEqual(edited['draft'],2)
        await self.request('/employees/'+e['id'],dict(name='stale',role='Developer',responsibilities='Review',expected_version=active['version']),method='PUT',expected=409)
        await self.request('/employees/'+e['id']+'/publish',dict(expected_version=edited['version']),expected=409)
        await self.request('/employees/'+e['id'],dict(expected_version=edited['version']),method='DELETE',expected=409)
        disabled=await self.request('/employees/'+e['id']+'/disable',dict(expected_version=edited['version']))
        self.assertEqual((await self.client.get('/api/os/runtime/identity',headers=self.headers_for('a'))).status_code,401)
        deleted=await self.request('/employees/'+e['id'],dict(expected_version=disabled['version']),method='DELETE')
        self.assertEqual(deleted['state'],'deleted');self.assertEqual(len((await self.request('/employees/'+e['id']))['requests']),1)
        await self.request('/employees/'+e['id']+'/publish',dict(expected_version=deleted['version']),expected=409)
        await self.request('/employees/'+e['id']+'/disable',dict(expected_version=deleted['version']),expected=409)
        restored=await self.request('/employees/'+e['id']+'/restore',dict(expected_version=deleted['version']))
        self.assertEqual(restored['state'],'disabled')
        enabled=await self.request('/employees/'+e['id']+'/enable',dict(expected_version=restored['version']))
        await self.request('/employees/'+e['id']+'/publish',dict(expected_version=enabled['version']),expected=409)
        await self.trial(e,'new-trial');await self.finish()
        self.assertEqual((await self.request('/employees/'+e['id']+'/publish',dict(expected_version=enabled['version'])))['state'],'active')
        self.assertEqual(len((await self.request('/employees/'+e['id']))['requests']),2)

    async def test_lost_stop_and_start_responses_resume_after_app_restart(self):
        import httpx
        from app.runtime.principals import FilePrincipals
        e,_=await self.create()
        for action,version,pending,final,revision in [('disable',1,'disabling','disabled',2),('enable',2,'enabling','draft',3)]:
            self.drop_admin_responses=1
            await self.request('/employees/'+e['id']+'/'+action,dict(expected_version=version),expected=502)
            self.assertEqual((await self.request('/state'))['employees'][0]['state'],pending)
            self.assertEqual(FilePrincipals(self.identities).document()['principals']['a']['revision'],revision)
            await self.web.aclose()
            self.web=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.make_app()),base_url='http://non1')
            result=await self.request('/employees/'+e['id']+'/'+action,dict(expected_version=version))
            self.assertEqual(result['state'],final)
            calls=[json.loads(raw) for method,_,raw in self.admin_http_calls if method=='PUT']
            self.assertEqual(calls[-2],calls[-1])
            self.assertEqual(FilePrincipals(self.identities).document()['principals']['a']['revision'],revision)
        await self.request('/employees/'+e['id']+'/publish',dict(expected_version=3),expected=409)

    async def test_preparation_delete_restore_and_reader_denial(self):
        body=dict(key='prep',name='Assistant',role='Support',responsibilities='Help')
        d=await self.request('/employee-drafts',body)
        await self.request('/employee-drafts/'+d['id'],dict(expected_version=1),method='DELETE',headers={'Authorization':'Bearer '+self.reader.read_text()},expected=403)
        deleted=await self.request('/employee-drafts/'+d['id'],dict(expected_version=1),method='DELETE')
        await self.request('/employee-drafts',dict(body,expected_version=2,name='Changed'),expected=409)
        restored=await self.request('/employee-drafts/'+d['id']+'/restore',dict(expected_version=deleted['version']))
        self.assertEqual(restored['state'],'preparing')
        await self.request('/employee-drafts',dict(body,name='Changed',expected_version=restored['version']))

    async def test_old_work_authorization_stays_revoked_after_reactivation(self):
        e,_=await self.create();run=await self.trial(e)
        store=self.console.store;await store.register_worker('old','instance','host',123)
        attempt=await store.claim('old','instance');raw=await store.get(run['run_id'])
        ctx=WorkAuthorizationContext('one',run['run_id'],attempt['id'],'old','instance',attempt['epoch'],attempt['authorization_epoch'],None,raw['input']['work_authorization_ref'])
        await self.verifier(ctx,'execute')
        stopped=await self.request('/employees/'+e['id']+'/disable',dict(expected_version=1))
        await self.request('/employees/'+e['id']+'/enable',dict(expected_version=stopped['version']))
        for stage in ('execute','accept_result'):
            with self.assertRaises(RuntimeErrorCode):await self.verifier(ctx,stage)

    async def test_failed_reactivation_revokes_execution_again(self):
        e,_=await self.create()
        headers=self.headers_for('a')
        self.assertEqual((await self.client.get('/api/os/runtime/identity',headers=headers)).status_code,200)
        stopped=await self.request('/employees/'+e['id']+'/disable',dict(expected_version=1))
        with patch.object(RuntimeAPI,'profiles',return_value=[]):
            await self.request('/employees/'+e['id']+'/enable',dict(expected_version=stopped['version']),expected=409)
        self.assertEqual((await self.request('/state'))['employees'][0]['state'],'disabled')
        self.assertEqual((await self.client.get('/api/os/runtime/identity',headers=headers)).status_code,401)

    async def test_scope_denies_lifecycle_and_account_reactivation(self):
        e,d=await self.create();other=await self.request('/departments',dict(name='Other'))
        self.config['operators'][0]['department_ids']=[other['id']]
        for action in ('disable','enable','restore'):
            await self.request('/employees/'+e['id']+'/'+action,dict(expected_version=1),expected=403)
        await self.request('/employees/'+e['id'],dict(expected_version=1),method='DELETE',expected=403)
        self.config['operators'][0].pop('department_ids')
        stopped=await self.request('/employees/'+e['id']+'/disable',dict(expected_version=1))
        self.config['operators'][0]['account_ids']=[]
        await self.request('/employees/'+e['id']+'/enable',dict(expected_version=stopped['version']),expected=403)

    async def test_batch_partial_failure_retries_identity_without_duplicates(self):
        d=await self.request('/departments',dict(name='Engineering'))
        body=dict(key='batch',name='Java developer',department_id=d['id'],template='assistant',accounts=['a','b'])
        original=RuntimeAPI.identity
        async def unavailable(api):
            if api.key=='b':raise TimeoutError()
            return await original(api)
        with patch.object(RuntimeAPI,'identity',unavailable):result=await self.request('/employee-batches',body)
        self.assertEqual([x['ok'] for x in result['items']],[True,False])
        retried=await self.request('/employee-batches',body)
        self.assertTrue(all(x['ok'] for x in retried['items']));self.assertEqual(retried['items'][0]['employee_id'],result['items'][0]['employee_id'])
        self.assertEqual(len((await self.request('/state'))['employees']),2)
        await self.request('/employee-batches',dict(body,name='Changed'),expected=409)
        await self.request('/employee-batches',dict(body,key='dups',accounts=['a','a']),expected=409)

class FiveNativeEmployees(EmployeeLifecycleTests):
    # Only this method is loaded by the native qualification command.
    async def check_five_independent_processes(self):
        for key in ['c','d','e']:
            token=self.tokens.get(key) or secrets.token_urlsafe(32);self.tokens[key]=token
            principal=copy.deepcopy(self.directory['principals']['a'])
            principal.update(subject='subject:'+key,actor='service:'+key)
            principal['tokens'][0]['sha256']=hashlib.sha256(token.encode()).hexdigest()
            self.directory['principals'][key]=principal;self.config['accounts'][key]={'key':key}
        profile=copy.deepcopy(self.profile)
        code="import json,time,uuid; s=str(uuid.uuid4()); started=time.time(); print(json.dumps(dict(type='session',session_id=s)),flush=True); time.sleep(4); print(json.dumps(dict(type='result',session_id=s,result=dict(summary='Java role fixture',evidence=['fixture:input'],execution_started_at=started,execution_finished_at=time.time()))),flush=True)"
        profile['launch']={'image':os.environ['DIOS_WORKITEM_TEST_IMAGE'],'command':['python','-c',code]}
        path=self.profiles/'review.json';path.write_text(json.dumps(profile));_,spec=read_profile(path)
        policy=json.loads(self.policy.path.read_text());policy['profiles']['review']['profile_digest']=spec.fingerprint()
        for permissions in policy['profiles']['review']['permissions'].values():
            for permission in permissions:permission['resource_version']=spec.fingerprint()
        self.policy.path.write_text(json.dumps(policy))
        for identity in self.directory['principals'].values():
            if 'review' not in identity['profiles']:continue
            for permission in identity['profiles']['review']['permissions']:permission['resource_version']=spec.fingerprint()
        self.save();self.spec=spec;self.config['templates']['assistant']=dict(sample(spec.fingerprint()),name='Java developer',role='Java developer')
        d=await self.request('/departments',dict(name='Engineering'))
        batch=await self.request('/employee-batches',dict(key='five-java',name='Java developer',department_id=d['id'],template='assistant',accounts=list('abcde')))
        self.assertTrue(all(x['ok'] for x in batch['items']),batch)
        employees=(await self.request('/state'))['employees'];self.assertEqual(len(employees),5)
        runs=[await self.trial(e) for e in employees]
        adapters=[DockerRuntimeAdapter('one') for _ in range(5)]
        try:
            tasks=[asyncio.create_task(Worker(self.console.store,a,'review',spec,self.console.provider,authorization_verifier=self.verifier,poll_interval=.05).once()) for a in adapters]
            results=await asyncio.gather(*tasks)
        finally:
            for a in adapters:a.client.close()
        self.assertEqual([r['state'] for r in results],['succeeded']*5)
        attempts=[r['attempts'][0] for r in results]
        self.assertEqual(len({a['session_id'] for a in attempts}),5)
        self.assertEqual(len({a['process_id'] for a in attempts}),5)
        self.assertTrue(all(a['process_id']>0 for a in attempts))
        self.assertLess(max(a['started_at'] for a in attempts),min(a['finished_at'] for a in attempts))
        timings=[]
        for e,run in zip(employees,runs):
            observed=await self.request('/employees/'+e['id']+'/runs/'+run['run_id'])
            timings.append(observed['verified_result'])
        self.assertLess(max(t['execution_started_at'] for t in timings),min(t['execution_finished_at'] for t in timings))
        for e in employees:
            active=await self.request('/employees/'+e['id']+'/publish',dict(expected_version=e['version']));self.assertEqual(active['state'],'active')
        self.assertEqual(len({json.loads(e['identity'])['id'] for e in employees}),5)
        # Runtime records provide the evidence; fixture exercises processes, not model quality.
        output=Path(os.environ.get('NON1_NATIVE_EVIDENCE','workspace/five-employees-evidence.json'))
        output.parent.mkdir(parents=True,exist_ok=True)
        output.write_text(json.dumps(dict(employees=[e['id'] for e in employees],runs=runs,attempts=attempts,timings=timings,synthetic=True),indent=2,default=str))
