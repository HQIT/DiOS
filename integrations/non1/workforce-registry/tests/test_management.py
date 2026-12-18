"""No.N1 API to real DiOS admission, persistence, worker and revocation."""
import asyncio
import copy
import hashlib
import json
import os
import sys
import unittest
from pathlib import Path
import httpx
from app.api.os import application_contracts
from app.runtime.authorization import WorkAuthorizationContext
from app.runtime.database import RuntimeErrorCode
from app.runtime.worker import Worker,read_profile
from app.runtime.docker_adapter import DockerRuntimeAdapter
from dios_workforce.service import create_app
from dios_workforce.registry import RegistryError
from test_runtime_integration import API
from test_registry import sample
import test_runtime_principals as fixtures

class RuntimeAPI(API):
    async def inputs(self):return (await self.request("GET","samples"))["items"]
    async def get(self,id):return await self.request('GET','runs/'+id)
    async def artifact(self,id,artifact_id):
        run=await self.get(id);a=next(x for x in run['artifacts'] if x['id']==artifact_id)
        response=await self.owner.client.get('/api/os/runtime/runs/'+id+'/artifacts/'+artifact_id+'/download',headers=self.owner.headers_for(self.key))
        if response.status_code!=200 or hashlib.sha256(response.content).hexdigest()!=a['digest']:raise RegistryError('ARTIFACT_DIGEST_MISMATCH')
        return response.content

class ManagementTests(unittest.IsolatedAsyncioTestCase):
    save=fixtures.PrincipalTests.save
    headers_for=fixtures.PrincipalTests.headers_for
    finish=fixtures.PrincipalTests.finish
    async def asyncSetUp(self):
        await fixtures.PrincipalTests.asyncSetUp(self)
        self.app.include_router(application_contracts.router,prefix='/api/os')
        self.operator=self.root/'admin.token';self.operator.write_text('operator-'+('x'*32));self.operator.chmod(0o600)
        self.reader=self.root/'reader.token';self.reader.write_text('reader-'+('y'*32));self.reader.chmod(0o600)
        fingerprint=(await RuntimeAPI(self,'a').profiles())[0]['profile_digest']
        self.config=dict(state_dir=str(self.root/'non1'),organization='Test organization',
            allowed_origins=['http://localhost:13592'],
            operators=[dict(id='admin',role='admin',token_file=str(self.operator)),dict(id='reader',role='reader',token_file=str(self.reader))],
            accounts={'a':{'key':'a'},'b':{'key':'b'}},templates={'assistant':sample(fingerprint)},
            admin={})
        from principal_admin_fixture import start
        self.config['admin']=await start(self)
        self.web=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.make_app()),base_url='http://non1')
        self.auth={'Authorization':'Bearer '+self.operator.read_text()}
    def make_app(self):return create_app(self.config,client_factory=lambda c:RuntimeAPI(self,c['key']))
    async def asyncTearDown(self):
        from principal_admin_fixture import close
        await close(self)
        await self.web.aclose();await fixtures.PrincipalTests.asyncTearDown(self)
    async def request(self,path,body=None,method='POST',expected=200,headers=None):
        response=await self.web.request('GET' if body is None else method,'/api/non1'+path,json=body,headers=headers or self.auth)
        self.assertEqual(response.status_code,expected,response.text);return response.json()
    async def employee(self,key='create-1',account='a'):
        d=await self.request('/departments',dict(name='研发部'))
        m=await self.request('/members',dict(name='负责人',department_id=d['id']))
        body=dict(key=key,name='研发助手',department_id=d['id'],owner_id=m['id'],template='assistant',account=account)
        e=await self.request('/employees',body)
        return e,d,m,body
    async def trial(self,e,key='trial-1'):
        return await self.request('/employees/'+e['id']+'/trial',dict(work_type='review',sample='first-item',goal='review',key=key))

    async def test_organization_cycles_versions_ownership_and_authorization(self):
        noauth=await self.web.get('/api/non1/state');self.assertEqual(noauth.status_code,401)
        await self.request('/departments',dict(name='Denied'),headers={'Authorization':'Bearer '+self.reader.read_text()},expected=403)
        await self.request('/departments',dict(name='Denied'),headers=dict(self.auth,Origin='https://evil.invalid'),expected=403)
        await self.request('/departments',dict(name='Stale create',expected_version=1),expected=409)
        inactive=await self.request('/departments',dict(name='Inactive department',active=False))
        self.assertFalse(inactive['active'])
        e,d,m,_=await self.employee()
        child=await self.request('/departments',dict(name='下级',parent_id=d['id']))
        await self.request('/departments/'+d['id'],dict(name='研发部',parent_id=child['id'],expected_version=1),method='PUT',expected=409)
        await self.request('/departments/'+d['id'],dict(name='研发部',expected_version=0),method='PUT',expected=409)
        await self.request('/members/'+m['id'],dict(name='负责人',department_id=d['id'],active=False,expected_version=1),method='PUT',expected=409)
        await self.request('/departments/'+d['id'],dict(name='研发部',active=False,expected_version=1),method='PUT',expected=409)
        await self.request('/employees/'+e['id']+'/publish',dict(expected_version=1),expected=409)
        response=await self.web.post('/api/non1/departments',content=b'x'*65537,headers=dict(self.auth,**{'Content-Type':'application/json'}))
        self.assertEqual(response.status_code,413)

    async def test_durable_create_trial_publish_run_and_disable(self):
        e,d,m,body=await self.employee()
        repeated=await self.request('/employees',body);self.assertEqual(e['id'],repeated['id'])
        await self.request('/employees',dict(body,name='conflict'),expected=409)
        trial=await self.trial(e);self.assertEqual((await self.trial(e))['run_id'],trial['run_id'])
        await self.request('/employees/'+e['id']+'/publish',dict(expected_version=1),expected=409)
        await self.finish()
        observed=await self.request('/employees/'+e['id']+'/runs/'+trial['run_id']);self.assertEqual(observed['state'],'succeeded')
        active=await self.request('/employees/'+e['id']+'/publish',dict(expected_version=1));self.assertEqual(active['state'],'active')
        body=dict(work_type='review',sample='first-item',goal='work',key='work-1')
        run=await self.request('/employees/'+e['id']+'/submit',body);await self.finish()
        self.assertEqual((await self.request('/employees/'+e['id']+'/runs/'+run['run_id']))['state'],'succeeded')
        await self.web.aclose();self.web=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.make_app()),base_url='http://non1')
        self.assertEqual((await self.request('/employees/'+e['id']+'/submit',body))['run_id'],run['run_id'])
        self.assertEqual(len((await self.request('/state'))['employees']),1)
        disabled=await self.request('/employees/'+e['id']+'/disable',dict(expected_version=active['version']));self.assertEqual(disabled['state'],'disabled')
        await self.request('/employees/'+e['id']+'/submit',dict(body,key='work-2'),expected=409)
        self.assertEqual((await self.client.get('/api/os/runtime/identity',headers=self.headers_for('a'))).status_code,401)
        self.assertEqual(len((await self.request('/employees/'+e['id']))['requests']),2)
        self.assertEqual(len((await self.request('/state'))['accounts']),1)

    async def test_disable_fences_inflight_work_and_foreign_run_is_rejected(self):
        e,_,_,_=await self.employee();trial=await self.trial(e)
        store=self.console.store;await store.register_worker('worker','instance','host',123)
        attempt=await store.claim('worker','instance');raw=await store.get(trial['run_id'])
        ctx=WorkAuthorizationContext('one',trial['run_id'],attempt['id'],'worker','instance',attempt['epoch'],attempt['authorization_epoch'],None,raw['input']['work_authorization_ref'])
        await self.verifier(ctx,'execute')
        second,_,_,_=await self.employee('second','b')
        await self.request('/employees/'+second['id']+'/runs/'+trial['run_id'],expected=409)
        await self.request('/employees/'+e['id']+'/disable',dict(expected_version=1))
        for stage in ('execute','accept_result'):
            with self.assertRaises(RuntimeErrorCode):await self.verifier(ctx,stage)

    async def test_corrupt_artifact_does_not_publish(self):
        e,_,_,_=await self.employee();trial=await self.trial(e);await self.finish()
        detail=await RuntimeAPI(self,'a').get(trial['run_id'])
        self.console.provider.path(detail['artifacts'][0]['digest']).write_bytes(b'corrupt')
        await self.request('/employees/'+e['id']+'/publish',dict(expected_version=1),expected=409)
        self.assertEqual((await self.request('/state'))['employees'][0]['state'],'draft')

    async def test_latest_unconfirmed_trial_blocks_publish(self):
        e,_,_,_=await self.employee();await self.trial(e);await self.finish()
        from unittest.mock import patch
        submitted=[]
        submit=RuntimeAPI.submit
        async def lose_receipt(client,**request):
            response=await submit(client,**request)
            submitted.append(response['id'])
            raise TimeoutError
        with patch.object(RuntimeAPI,'submit',lose_receipt):
            await self.request('/employees/'+e['id']+'/trial',dict(work_type='review',sample='first-item',goal='review',key='second'),expected=503)
        await self.request('/employees/'+e['id']+'/publish',dict(expected_version=1),expected=409)
        run=await self.trial(e,'second');await self.finish()
        self.assertEqual(submitted,[run['run_id']])
        self.assertEqual((await self.request('/employees/'+e['id']+'/publish',dict(expected_version=1)))['state'],'active')

    async def test_versioned_state_projects_real_records_and_retains_authorization(self):
        self.assertEqual((await self.web.get('/api/v1/state')).status_code,401)
        empty=(await self.web.get('/api/v1/state',headers=self.auth)).json()
        self.assertEqual(empty['work'],[]);self.assertEqual(empty['work_total'],0)
        e,_,_,_=await self.employee();trial=await self.trial(e)
        snapshot=(await self.web.get('/api/v1/state',headers=self.auth)).json()
        self.assertEqual(snapshot['work_total'],1)
        self.assertEqual(snapshot['work'][0]['run_id'],trial['run_id'])
        self.assertEqual(snapshot['work'][0]['state'],'unconfirmed')
        self.assertIsNone(snapshot['work'][0]['observed_at'])
        await self.finish();await self.request('/employees/'+e['id']+'/runs/'+trial['run_id'])
        reader={'Authorization':'Bearer '+self.reader.read_text()}
        snapshot=(await self.web.get('/api/v1/state',headers=reader)).json()
        self.assertEqual(snapshot['role'],'reader')
        self.assertEqual(snapshot['work'][0]['state'],'succeeded')
        self.assertGreater(snapshot['work'][0]['observed_at'],0)
        denied=await self.web.post('/api/v1/departments',json={'name':'Denied'},headers=reader)
        self.assertEqual(denied.status_code,403)
        self.assertEqual(snapshot['work'],(await self.request('/state'))['work'])

    async def check_actual_container_process_session_and_artifact(self):
        profile=copy.deepcopy(self.profile)
        code="import json,time,uuid; s=str(uuid.uuid4()); print(json.dumps(dict(type='session',session_id=s)),flush=True); time.sleep(.5); print(json.dumps(dict(type='result',session_id=s,result=dict(summary='Native No.N1 result',evidence=['fixture:input']))),flush=True)"
        profile['launch']={'image':os.environ['DIOS_WORKITEM_TEST_IMAGE'],'command':['python','-c',code]}
        path=self.profiles/'review.json';path.write_text(json.dumps(profile));_,spec=read_profile(path)
        config=json.loads(self.policy.path.read_text());row=config['profiles']['review'];row['profile_digest']=spec.fingerprint()
        for permissions in row['permissions'].values():
            for p in permissions:p['resource_version']=spec.fingerprint()
        self.policy.path.write_text(json.dumps(config))
        for identity in self.directory['principals'].values():
            for p in identity['profiles']['review']['permissions']:p['resource_version']=spec.fingerprint()
        self.save();self.config['templates']['assistant']=sample(spec.fingerprint())
        e,_,_,_=await self.employee();trial=await self.trial(e)
        adapter=DockerRuntimeAdapter('one')
        try:result=await Worker(self.console.store,adapter,'review',spec,self.console.provider,authorization_verifier=self.verifier,poll_interval=.05).once()
        finally:adapter.client.close()
        self.assertEqual(result['state'],'succeeded');attempt=result['attempts'][0]
        self.assertTrue(attempt['session_id']);self.assertGreater(attempt['process_id'],0)
        self.assertTrue((await self.request('/employees/'+e['id']+'/runs/'+trial['run_id']))['artifacts'])
        self.assertEqual((await self.request('/employees/'+e['id']+'/publish',dict(expected_version=1)))['state'],'active')

class NativeManagementTests(unittest.IsolatedAsyncioTestCase):
    save=ManagementTests.save
    headers_for=ManagementTests.headers_for
    asyncSetUp=ManagementTests.asyncSetUp
    asyncTearDown=ManagementTests.asyncTearDown
    make_app=ManagementTests.make_app
    request=ManagementTests.request
    employee=ManagementTests.employee
    trial=ManagementTests.trial
    test_actual_container_process_session_and_artifact=ManagementTests.check_actual_container_process_session_and_artifact
