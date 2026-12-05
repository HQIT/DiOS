"""Department API isolation with real DiOS admission and E2AG revocation."""
import json
import unittest
import httpx
from dios_workforce.registry import Registry, RegistryError
from dios_workforce.organization import Organization
import test_management as fixtures


class DepartmentAccessTests(unittest.IsolatedAsyncioTestCase):
    save = fixtures.ManagementTests.save
    headers_for = fixtures.ManagementTests.headers_for
    finish = fixtures.ManagementTests.finish
    asyncSetUp = fixtures.ManagementTests.asyncSetUp
    asyncTearDown = fixtures.ManagementTests.asyncTearDown
    make_app = fixtures.ManagementTests.make_app
    request = fixtures.ManagementTests.request
    employee = fixtures.ManagementTests.employee
    trial = fixtures.ManagementTests.trial

    async def prepare(self):
        a, da, ma, body = await self.employee('a', 'a')
        b, db, mb, _ = await self.employee('b', 'b')
        token = self.root/'department.token'
        token.write_text('department-'+'z'*32);token.chmod(0o600)
        self.scoped = dict(id='department-admin',role='admin',token_file=str(token),department_ids=[da['id']],account_ids=['a'])
        self.config['operators'].append(self.scoped)
        self.config['operators'][1]['department_ids']=[da['id']]
        self.scoped_headers={'Authorization':'Bearer '+token.read_text()}
        return a,da,ma,b,db,mb,body

    async def test_state_filters_before_limit_and_counts_same_scope(self):
        a,da,ma,b,db,mb,_ = await self.prepare()
        trial = await self.trial(a)
        r=Registry(self.config['state_dir'])
        try:
            Organization(r)
            with r.db:
                for n in range(101):
                    r.db.execute('INSERT INTO non1_requests(key,employee,revision,kind,request) VALUES (?,?,?,?,?)',
                        ('other-'+str(n),b['id'],1,'trial',json.dumps(dict(goal='foreign secret'))))
        finally:r.close()
        for headers in (self.scoped_headers,{'Authorization':'Bearer '+self.reader.read_text()}):
            view=await self.request('/state',headers=headers)
            self.assertEqual([d['id'] for d in view['departments']],[da['id']])
            self.assertEqual([m['id'] for m in view['members']],[ma['id']])
            self.assertEqual([e['id'] for e in view['employees']],[a['id']])
            self.assertEqual(view['work_total'],1)
            self.assertEqual(view['work'][0]['run_id'],trial['run_id'])
            self.assertNotIn('foreign secret',json.dumps(view))
            self.assertFalse(view['access']['manage_hierarchy'])
        self.assertEqual((await self.request('/state'))['work_total'],102)

    async def test_foreign_employee_all_routes_deny_before_upstream(self):
        a,da,ma,b,db,mb,_ = await self.prepare()
        trial=await self.trial(b)
        from unittest.mock import patch
        from test_management import RuntimeAPI
        base='/employees/'+b['id']
        with patch.object(RuntimeAPI,'get',side_effect=AssertionError('foreign SDK read')),patch.object(RuntimeAPI,'submit',side_effect=AssertionError('foreign SDK dispatch')):
            for path in (base,base+'/inputs',base+'/runs/'+trial['run_id'],'/employees/unknown'):
                await self.request(path,headers=self.scoped_headers,expected=403)
            for action in ('trial','submit'):
                await self.request(base+'/'+action,dict(work_type='review',sample='first-item',goal='Denied',key='deny'),headers=self.scoped_headers,expected=403)
            for action in ('publish','disable'):
                await self.request(base+'/'+action,dict(expected_version=1),headers=self.scoped_headers,expected=403)
        self.assertEqual((await self.request(base))['employee']['state'],'draft')

    async def test_scoped_admin_lifecycle_still_uses_e2ag(self):
        a,da,ma,b,db,mb,_ = await self.prepare()
        self.auth=self.scoped_headers
        trial=await self.trial(a);await self.finish()
        self.assertEqual((await self.request('/employees/'+a['id']+'/runs/'+trial['run_id']))['state'],'succeeded')
        active=await self.request('/employees/'+a['id']+'/publish',dict(expected_version=1))
        run=await self.request('/employees/'+a['id']+'/submit',dict(work_type='review',sample='first-item',goal='scoped work',key='work'))
        await self.request('/employees/'+a['id']+'/disable',dict(expected_version=active['version']))
        self.assertEqual((await self.client.get('/api/os/runtime/identity',headers=self.headers_for('a'))).status_code,401)
        self.assertTrue(run['run_id'])
        self.assertEqual((await self.request('/state'))['work_total'],2)

    async def test_members_and_hierarchy_require_source_and_destination_authority(self):
        a,da,ma,b,db,mb,_ = await self.prepare()
        for path,body,method in (
            ('/departments',dict(name='New'), 'POST'),
            ('/departments/'+da['id'],dict(name='Moved',parent_id=db['id'],expected_version=1),'PUT'),
            ('/members',dict(name='Foreign',department_id=db['id']),'POST'),
            ('/members/'+ma['id'],dict(name='Moved',department_id=db['id'],expected_version=1),'PUT'),
            ('/members/'+mb['id'],dict(name='Stolen',department_id=da['id'],expected_version=1),'PUT')):
            await self.request(path,body,method,403,self.scoped_headers)
        created=await self.request('/members',dict(name='Local colleague',department_id=da['id']),headers=self.scoped_headers)
        self.assertEqual(created['department_id'],da['id'])
        # A person visible in A may also lead B: local access must not control that foreign reference.
        await self.request('/departments/'+db['id'],dict(name='B',leader_id=created['id'],expected_version=1),method='PUT')
        await self.request('/members/'+created['id'],dict(name='Changed',department_id=da['id'],expected_version=1),method='PUT',headers=self.scoped_headers,expected=403)

    async def test_creation_requires_department_owner_and_allocated_identity(self):
        da=await self.request('/departments',dict(name='A'));db=await self.request('/departments',dict(name='B'))
        ma=await self.request('/members',dict(name='A owner',department_id=da['id']))
        mb=await self.request('/members',dict(name='B owner',department_id=db['id']))
        operator=self.config['operators'][0];operator.update(department_ids=[da['id']],account_ids=['a'])
        body=dict(key='new',name='Scoped assistant',department_id=da['id'],owner_id=ma['id'],template='assistant',account='a')
        for change in (dict(department_id=db['id']),dict(owner_id=mb['id']),dict(account='b')):
            await self.request('/employees',dict(body,**change),expected=403)
        self.assertEqual((await self.request('/state'))['accounts'],['a'])
        employee=await self.request('/employees',body)
        self.assertEqual((await self.request('/employees',body))['id'],employee['id'])
        self.assertEqual((await self.request('/state'))['accounts'],[])

    async def test_reader_empty_scope_and_both_api_prefixes(self):
        a,da,ma,b,db,mb,_=await self.prepare()
        reader={'Authorization':'Bearer '+self.reader.read_text()}
        for prefix in ('/api/v1','/api/non1'):
            self.assertEqual((await self.web.get(prefix+'/employees/'+b['id'],headers=reader)).status_code,403)
            self.assertEqual((await self.web.get(prefix+'/employees/'+a['id'],headers=reader)).status_code,200)
            self.assertEqual((await self.web.post(prefix+'/employees/'+a['id']+'/disable',json={'expected_version':1},headers=reader)).status_code,403)
        self.config['operators'][1]['department_ids']=[]
        empty=await self.request('/state',headers=reader)
        for key in ('departments','members','employees','work','accounts'):self.assertEqual(empty[key],[])
        self.assertEqual(empty['work_total'],0)
        await self.request('/employees/'+a['id'],headers=reader,expected=403)

    async def test_invalid_scope_configuration_fails_closed(self):
        for bad in (None,'all',['a','a'],[1]):
            self.config['operators'][0]['department_ids']=bad
            with self.assertRaisesRegex(RegistryError,'INVALID_OPERATOR_SCOPE'):self.make_app()
