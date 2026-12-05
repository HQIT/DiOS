"""Managed template revisions and employee history use existing governance gates."""
import copy
import json
import unittest
import httpx
import test_management as fixtures
from test_registry import sample

class TemplateTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.ManagementTests.asyncSetUp
    asyncTearDown=fixtures.ManagementTests.asyncTearDown
    request=fixtures.ManagementTests.request
    save=fixtures.ManagementTests.save
    make_app=fixtures.ManagementTests.make_app
    headers_for=fixtures.ManagementTests.headers_for
    trial=fixtures.ManagementTests.trial
    finish=fixtures.ManagementTests.finish

    async def test_immutable_template_versions_restart_and_employee_snapshots(self):
        before=self.identities.read_bytes()
        old=await self.request('/job-templates/assistant')
        dept=await self.request('/departments',dict(name='Engineering'))
        e=await self.request('/employees',dict(key='alice',name='Alice',department_id=dept['id'],template='assistant',account='a',template_version=old['version']))
        changed=dict(old['definition'],name='New template',audience='Engineers',capability_refs=['review','analysis'],knowledge_refs=['docs:java'])
        result=await self.request('/job-templates/assistant',dict(definition=changed,expected_version=old['version']),method='PUT')
        self.assertEqual(result['revision'],2)
        await self.request('/job-templates/assistant',dict(definition=old['definition'],expected_version=old['version']),method='PUT',expected=409)
        await self.request('/employees',dict(key='bob',name='Bob',department_id=dept['id'],template='assistant',account='b',template_version=old['version']),expected=409)
        await self.web.aclose();self.web=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.make_app()),base_url='http://non1')
        history=await self.request('/job-templates/assistant')
        self.assertEqual([r['revision'] for r in history['revisions']],[2,1])
        self.assertEqual(history['revisions'][1]['definition'],old['definition'])
        self.assertEqual(history['definition'],changed)
        employee=await self.request('/employees/'+e['id'])
        self.assertEqual(json.loads(employee['revisions'][0]['definition'])['knowledge_refs'],[])
        self.assertEqual(self.identities.read_bytes(),before)

    async def test_new_template_validation_permissions_and_creation(self):
        old=await self.request('/job-templates/assistant');body=dict(id='java-review',definition=dict(old['definition'],name='Java reviewer'),expected_version=None)
        denied={'Authorization':'Bearer '+self.reader.read_text()}
        await self.request('/job-templates',body,headers=denied,expected=403)
        self.config['operators'][0]['department_ids']=[]
        await self.request('/job-templates',body,expected=403)
        self.config['operators'][0].pop('department_ids')
        created=await self.request('/job-templates',body)
        self.assertEqual(await self.request('/job-templates',body),created)
        self.assertEqual(created['revision'],1)
        for delta in [dict(bindings={}),dict(capability_refs=['bad ref']),dict(bindings={'review':dict(profile_id='review',profile_digest='bad',requires={})}),dict(bindings={'review':dict(profile_id='review',profile_digest='a'*64,requires={'x':'invalid spec'})})]:
            await self.request('/job-templates/java-review',dict(definition=dict(body['definition'],**delta),expected_version=created['version']),method='PUT',expected=409)
        await self.request('/job-templates/java-review',dict(definition=body['definition'],expected_version=created['version']),method='PUT',headers=denied,expected=403)
        read=await self.request('/job-templates/java-review',headers=denied);self.assertEqual(read['revision'],1)
        dept=await self.request('/departments',dict(name='Engineering'))
        await self.request('/employees',dict(key='new',name='Java 1',department_id=dept['id'],template='java-review',account='a',template_version=created['version']))
        self.assertEqual((await self.request('/state'))['employees'][0]['state'],'draft')

    async def test_history_keeps_revision_run_attempt_session_artifact_links_and_scope(self):
        dept=await self.request('/departments',dict(name='Engineering'))
        e=await self.request('/employees',dict(key='history',name='Alice',department_id=dept['id'],template='assistant',account='a'))
        trial=await self.trial(e);await self.finish()
        observed=await self.request('/employees/'+e['id']+'/runs/'+trial['run_id'])
        self.assertTrue(observed['attempts'][0]['id']);self.assertTrue(observed['artifacts'][0]['id'])
        edited=await self.request('/employees/'+e['id'],dict(name='Alice II',role='Review',responsibilities='Changed',expected_version=1),method='PUT')
        history=await self.request('/employees/'+e['id'])
        self.assertEqual([r['revision'] for r in history['revisions']],[1,2])
        request=history['requests'][0];self.assertEqual(request['revision'],1);self.assertEqual(request['run_id'],trial['run_id'])
        self.assertEqual(json.loads(request['observation'])['attempts'],observed['attempts'])
        await self.request('/employees/'+e['id']+'/publish',dict(expected_version=edited['version']),expected=409)
        other=await self.request('/departments',dict(name='Other'));self.config['operators'][0]['department_ids']=[other['id']]
        await self.request('/employees/'+e['id'],expected=403)
