"""Job references and template snapshots do not convey execution privileges."""
import copy
import hashlib
import secrets
import unittest
import test_management as fixtures

class JobCatalogTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.ManagementTests.asyncSetUp
    asyncTearDown=fixtures.ManagementTests.asyncTearDown
    request=fixtures.ManagementTests.request
    save=fixtures.ManagementTests.save
    make_app=fixtures.ManagementTests.make_app
    headers_for=fixtures.ManagementTests.headers_for

    async def job(self):
        return await self.request('/jobs',dict(name='Java developer',responsibilities='Develop Java services',requirements='Java experience'))

    async def department(self):
        return await self.request('/departments',dict(name='Engineering'))

    async def test_catalog_version_scope_and_no_authorization_side_effect(self):
        before=self.identities.read_bytes()
        job=await self.job()
        changed=await self.request('/jobs/'+job['id'],dict(name='Senior Java developer',responsibilities='Review services',expected_version=job['version']),method='PUT')
        self.assertEqual(changed['id'],job['id']);self.assertEqual(changed['version'],2)
        await self.request('/jobs/'+job['id'],dict(name='stale',responsibilities='stale',expected_version=1),method='PUT',expected=409)
        await self.request('/jobs',dict(name='Reader job',responsibilities='No'),headers={'Authorization':'Bearer '+self.reader.read_text()},expected=403)
        self.config['operators'][0]['department_ids']=[]
        await self.request('/jobs',dict(name='Scoped job',responsibilities='No'),expected=403)
        await self.request('/job-templates/assistant/job',dict(job_id=job['id'],expected_version=0),method='PUT',expected=403)
        self.assertEqual(self.identities.read_bytes(),before)

    async def test_template_assignment_version_mismatch_and_employee_snapshot(self):
        job=await self.job();dept=await self.department()
        t=await self.request('/job-templates/assistant/job',dict(job_id=job['id'],expected_version=0),method='PUT')
        body=dict(key='employee-a',name='Alice',department_id=dept['id'],template='assistant',template_version=t['version'],job_id=job['id'],account='a')
        await self.request('/employees',dict(body,job_id=None),expected=409)
        await self.request('/employees',dict(body,template_version='stale'),expected=409)
        e=await self.request('/employees',body)
        state=await self.request('/state');original=state['employees'][0]
        self.assertEqual(original['definition']['job_id'],job['id'])
        updated=await self.request('/job-templates/assistant/job',dict(job_id=None,expected_version=1),method='PUT')
        self.assertNotEqual(updated['version'],t['version'])
        await self.request('/job-templates/assistant/job',dict(job_id=job['id'],expected_version=1),method='PUT',expected=409)
        state=await self.request('/state');self.assertEqual(state['employees'][0],original)
        await self.request('/jobs/'+job['id'],dict(name='Renamed job',responsibilities='New shared duties',expected_version=1),method='PUT')
        self.assertEqual((await self.request('/state'))['employees'][0],original)
        edited=await self.request('/employees/'+e['id'],dict(name='Alice II',role='Employee description',responsibilities='Individual duties',job_id=None,expected_version=e['version']),method='PUT')
        self.assertEqual(edited['draft'],2)
        from dios_workforce.registry import Registry
        r=Registry(self.config['state_dir'])
        try:
            self.assertEqual(r.revision(e['id'],1)['job_id'],job['id'])
            self.assertIsNone(r.revision(e['id'],2)['job_id'])
        finally:r.close()

    async def test_retired_job_rejects_new_assignment_keeps_existing(self):
        job=await self.job()
        body=dict(key='prepared',name='Alice',job_id=job['id'],role='Legacy description',responsibilities='Code')
        draft=await self.request('/employee-drafts',body)
        await self.request('/jobs/'+job['id'],dict(name=job['name'],responsibilities=job['responsibilities'],active=False,expected_version=1),method='PUT')
        await self.request('/employee-drafts',dict(body,expected_version=draft['version'],name='Alice II'))
        self.assertEqual((await self.request('/employee-drafts',dict(body,key='new'),expected=409))['error'],'JOB_INACTIVE')
        await self.request('/employee-drafts',dict(body,key='unknown',job_id='job-missing'),expected=409)
        await self.request('/job-templates/assistant/job',dict(job_id=job['id'],expected_version=0),method='PUT',expected=409)
        self.assertEqual(len((await self.request('/state'))['employee_drafts']),1)
        legacy=dict(body,expected_version=2);legacy.pop('job_id')
        saved=await self.request('/employee-drafts',legacy)
        self.assertEqual(saved['job_id'],job['id'])

    async def test_legacy_descriptions_do_not_create_jobs_and_prepare_then_bind(self):
        dept=await self.department()
        legacy=await self.request('/employee-drafts',dict(key='legacy',name='Alice',role='Java developer',responsibilities='Review',department_id=dept['id']))
        state=await self.request('/state');self.assertEqual(state['jobs'],[])
        job=await self.job()
        value={k:legacy[k] for k in ('key','name','role','responsibilities','department_id','expected_outputs','prerequisites')}
        assigned=await self.request('/employee-drafts',dict(value,job_id=job['id'],expected_version=legacy['version']))
        e=await self.request('/employees',dict(key='legacy',name='Alice',department_id=dept['id'],draft_version=assigned['version'],template='assistant',account='a'))
        state=await self.request('/state');self.assertEqual(state['employee_drafts'],[])
        self.assertEqual(state['employees'][0]['definition']['job_id'],job['id'])
        self.assertEqual(state['employees'][0]['id'],e['id']);self.assertEqual(e['id'],legacy['id'])

    async def test_one_job_five_employees_independent_identities_and_pinned_batch(self):
        for key in 'cde':
            token=self.tokens.get(key) or secrets.token_urlsafe(32);self.tokens[key]=token
            identity=copy.deepcopy(self.directory['principals']['a']);identity.update(subject='subject:'+key,actor='service:'+key)
            identity['tokens'][0]['sha256']=hashlib.sha256(token.encode()).hexdigest()
            self.directory['principals'][key]=identity;self.config['accounts'][key]={'key':key}
        self.save();job=await self.job();dept=await self.department()
        t=await self.request('/job-templates/assistant/job',dict(job_id=job['id'],expected_version=0),method='PUT')
        body=dict(key='five',name='Java developer',job_id=job['id'],template='assistant',template_version=t['version'],department_id=dept['id'],accounts=list('abcde'))
        result=await self.request('/employee-batches',body);self.assertTrue(all(x['ok'] for x in result['items']),result)
        self.assertEqual(await self.request('/employee-batches',body),result)
        state=await self.request('/state');employees=state['employees']
        self.assertEqual(len(employees),5);self.assertEqual(len({e['principal'] for e in employees}),5)
        self.assertEqual({e['definition']['job_id'] for e in employees},{job['id']})
        self.assertEqual({e['state'] for e in employees},{'draft'})
        detail=await self.request('/job-templates/assistant')
        await self.request('/job-templates/assistant',dict(definition=dict(detail['definition'],responsibilities='Updated template'),expected_version=detail['version']),method='PUT')
        await self.request('/employee-batches',body,expected=409)
        self.assertEqual((await self.request('/state'))['employees'],employees)
