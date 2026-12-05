"""Multiple affiliations: source/destination authorization and E2AG-safe removal."""
import json
import unittest
from dios_workforce.registry import Registry
from dios_workforce.organization import Organization
import test_management as fixtures

class MembershipTests(unittest.IsolatedAsyncioTestCase):
    save=fixtures.ManagementTests.save
    headers_for=fixtures.ManagementTests.headers_for
    finish=fixtures.ManagementTests.finish
    asyncSetUp=fixtures.ManagementTests.asyncSetUp
    asyncTearDown=fixtures.ManagementTests.asyncTearDown
    make_app=fixtures.ManagementTests.make_app
    request=fixtures.ManagementTests.request
    employee=fixtures.ManagementTests.employee
    trial=fixtures.ManagementTests.trial
    async def pair(self):
        a=await self.request('/departments',dict(name='A'))
        b=await self.request('/departments',dict(name='B private'))
        m=await self.request('/members',dict(name='Shared',department_id=a['id'],memberships=[dict(department_id=a['id'],position='Engineer'),dict(department_id=b['id'],position='Lead')]))
        return a,b,m
    async def test_primary_change_and_removal_keep_one_person_and_history(self):
        a,b,m=await self.pair()
        self.assertEqual(len((await self.request('/state'))['members']),1)
        changed=await self.request('/members/'+m['id'],dict(name='Shared',department_id=b['id'],memberships=[dict(department_id=a['id']),dict(department_id=b['id'])],expected_version=1),method='PUT')
        self.assertEqual(changed['id'],m['id']);self.assertEqual(changed['department_id'],b['id'])
        removed=await self.request('/members/'+m['id'],dict(name='Shared',department_id=b['id'],memberships=[dict(department_id=b['id'])],expected_version=2),method='PUT')
        self.assertEqual(len(removed['memberships']),1)
        self.assertEqual((await self.request('/state'))['members'][0]['id'],m['id'])
        await self.request('/members/'+m['id'],dict(name='Stale',department_id=a['id'],expected_version=1),method='PUT',expected=409)
        await self.request('/members',dict(name='Duplicate',department_id=a['id'],memberships=[dict(department_id=a['id']),dict(department_id=a['id'])]),expected=409)
        r=Registry(self.config['state_dir'])
        try:self.assertEqual(r.db.execute('SELECT count(*) FROM non1_audit WHERE resource=?',(m['id'],)).fetchone()[0],3)
        finally:r.close()
    async def test_scoped_view_hides_other_affiliations_and_denies_global_edits(self):
        a,b,m=await self.pair()
        self.config['operators'][0]['department_ids']=[b['id']]
        view=await self.request('/state');person=view['members'][0]
        self.assertEqual(len(view['members']),1);self.assertFalse(person['can_edit'])
        self.assertIsNone(person['primary_department_id']);self.assertFalse(person['memberships'][0]['is_primary'])
        self.assertNotIn(a['id'],json.dumps(view))
        await self.request('/members/'+m['id'],dict(name='Hijack',department_id=b['id'],expected_version=1),method='PUT',expected=403)
        await self.request('/members/'+m['id'],dict(expected_version=1),method='DELETE',expected=403)
        await self.request('/members',dict(name='Unauthorized',department_id=b['id'],memberships=[dict(department_id=b['id']),dict(department_id=a['id'])]),expected=403)
    async def test_secondary_department_blocks_deletion_and_member_restore_checks_all(self):
        a,b,m=await self.pair()
        await self.request('/departments/'+b['id'],dict(expected_version=1),method='DELETE',expected=409)
        await self.request('/departments/'+b['id'],dict(name='B',active=False,expected_version=1),method='PUT',expected=409)
        gone=await self.request('/members/'+m['id'],dict(expected_version=1),method='DELETE')
        await self.request('/departments/'+b['id'],dict(expected_version=1),method='DELETE')
        await self.request('/members/'+m['id']+'/restore',dict(expected_version=gone['version']),expected=409)
    async def test_legacy_migration_and_old_api_preserve_secondary_affiliations(self):
        a,b,m=await self.pair()
        r=Registry(self.config['state_dir'])
        try:
            with r.db:r.db.execute('DELETE FROM non1_memberships WHERE member_id=?',(m['id'],))
            self.assertEqual(len(Organization(r).get('members',m['id'])['memberships']),1)
        finally:r.close()
        changed=await self.request('/members/'+m['id'],dict(name='Shared',department_id=a['id'],memberships=[dict(department_id=a['id']),dict(department_id=b['id'])],expected_version=1),method='PUT')
        renamed=await self.request('/members/'+m['id'],dict(name='Renamed',department_id=a['id'],expected_version=changed['version']),method='PUT')
        self.assertEqual(len(renamed['memberships']),2)
    async def test_removal_requires_e2ag_disable_and_never_grants_identity(self):
        e,a,m,_=await self.employee();b=await self.request('/departments',dict(name='B'))
        before=(await self.client.get('/api/os/runtime/identity',headers=self.headers_for('a'))).json()
        both=await self.request('/members/'+m['id'],dict(name=m['name'],department_id=b['id'],memberships=[dict(department_id=a['id']),dict(department_id=b['id'])],expected_version=1),method='PUT')
        self.assertEqual((await self.client.get('/api/os/runtime/identity',headers=self.headers_for('a'))).json(),before)
        body=dict(name=m['name'],department_id=b['id'],memberships=[dict(department_id=b['id'])],expected_version=both['version'])
        denied=await self.request('/members/'+m['id'],body,method='PUT',expected=409)
        self.assertEqual(denied['error'],'MEMBERSHIP_EXECUTION_IN_USE')
        await self.request('/employees/'+e['id']+'/disable',dict(expected_version=e['version']))
        self.assertEqual((await self.client.get('/api/os/runtime/identity',headers=self.headers_for('a'))).status_code,401)
        removed=await self.request('/members/'+m['id'],body,method='PUT')
        self.assertEqual([x['department_id'] for x in removed['memberships']],[b['id']])
        self.assertEqual((await self.request('/employees/'+e['id']))['employee']['id'],e['id'])
