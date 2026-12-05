"""Preparation records cannot execute until bound to governed runtime identities."""
import unittest
from unittest.mock import patch
import test_management as fixtures
from test_management import RuntimeAPI

class EmployeePreparationTests(unittest.IsolatedAsyncioTestCase):
    save=fixtures.ManagementTests.save
    headers_for=fixtures.ManagementTests.headers_for
    finish=fixtures.ManagementTests.finish
    asyncSetUp=fixtures.ManagementTests.asyncSetUp
    asyncTearDown=fixtures.ManagementTests.asyncTearDown
    make_app=fixtures.ManagementTests.make_app
    request=fixtures.ManagementTests.request
    trial=fixtures.ManagementTests.trial
    async def draft(self,key='prepared',department=None):
        return await self.request('/employee-drafts',dict(key=key,name='Knowledge assistant',role='Knowledge consultant',responsibilities='Answer from authorized documents with citations',department_id=department,expected_outputs=['Cited answer'],prerequisites=['Confirmed human owner','Authorized knowledge']))
    async def test_preparation_is_durable_idempotent_and_cannot_execute(self):
        with patch.object(RuntimeAPI,'identity',side_effect=AssertionError('no runtime for preparation')):
            draft=await self.draft();self.assertEqual((await self.draft())['id'],draft['id'])
        state=await self.request('/state');self.assertEqual(len(state['employee_drafts']),1);self.assertEqual(state['employees'],[])
        with patch.object(RuntimeAPI,'submit',side_effect=AssertionError('unbound execution')):
            for action in ('trial','submit'):
                await self.request('/employees/'+draft['id']+'/'+action,dict(key='denied',goal='deny',work_type='review',sample='first-item'),expected=409)
            await self.request('/employees/'+draft['id']+'/publish',dict(expected_version=1),expected=409)
        self.assertEqual((await self.request('/state'))['employee_drafts'][0]['expected_outputs'],['Cited answer'])
        await self.request('/employee-drafts',dict(key='prepared',name='Changed',role='Role',responsibilities='Changed'),expected=409)
    async def test_preparation_scope_and_reader_permissions(self):
        a=await self.request('/departments',dict(name='A'));b=await self.request('/departments',dict(name='B'))
        org=await self.draft('org');local=await self.draft('local',a['id']);foreign=await self.draft('foreign',b['id'])
        self.config['operators'][0]['department_ids']=[a['id']]
        self.assertEqual([d['id'] for d in (await self.request('/state'))['employee_drafts']],[local['id']])
        for key,dep in [('org',a['id']),('foreign',a['id']),('new',None),('new-foreign',b['id'])]:
            await self.request('/employee-drafts',dict(key=key,name='Denied',role='Role',responsibilities='Denied',department_id=dep,expected_version=1),expected=403)
        await self.request('/employee-drafts',dict(key='reader',name='Denied',role='Role',responsibilities='Denied'),headers={'Authorization':'Bearer '+self.reader.read_text()},expected=403)
    async def test_binding_preserves_employee_id_and_requires_trial_e2ag(self):
        d=await self.request('/departments',dict(name='A'));m=await self.request('/members',dict(name='Owner',department_id=d['id']))
        draft=await self.draft('bind',d['id'])
        body=dict(key='bind',name=draft['name'],department_id=d['id'],owner_id=m['id'],template='assistant',account='a')
        await self.request('/employees',body,expected=409)
        body['draft_version']=draft['version'];e=await self.request('/employees',body)
        self.assertEqual(e['id'],draft['id']);self.assertEqual((await self.request('/employees',body))['id'],draft['id'])
        state=await self.request('/state');self.assertEqual(state['employee_drafts'],[])
        self.assertEqual(state['employees'][0]['definition']['role'],draft['role'])
        self.assertEqual(state['employees'][0]['definition']['responsibilities'],draft['responsibilities'])
        await self.request('/employees/'+e['id']+'/publish',dict(expected_version=1),expected=409)
        await self.trial(e);await self.finish()
        active=await self.request('/employees/'+e['id']+'/publish',dict(expected_version=1))
        await self.request('/employees/'+e['id']+'/disable',dict(expected_version=active['version']))
        self.assertEqual((await self.client.get('/api/os/runtime/identity',headers=self.headers_for('a'))).status_code,401)
