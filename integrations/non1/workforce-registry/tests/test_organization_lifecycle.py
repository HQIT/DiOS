"""Recoverable deletion via authenticated APIs, retaining historical and E2AG references."""
import unittest
import test_management as fixtures
from dios_workforce.organization import Organization
from dios_workforce.registry import Registry

class OrganizationLifecycleTests(unittest.IsolatedAsyncioTestCase):
    save=fixtures.ManagementTests.save
    headers_for=fixtures.ManagementTests.headers_for
    finish=fixtures.ManagementTests.finish
    asyncSetUp=fixtures.ManagementTests.asyncSetUp
    asyncTearDown=fixtures.ManagementTests.asyncTearDown
    make_app=fixtures.ManagementTests.make_app
    request=fixtures.ManagementTests.request
    employee=fixtures.ManagementTests.employee
    trial=fixtures.ManagementTests.trial

    async def test_member_delete_restore_retains_id_and_audit_with_stale_write_guard(self):
        d=await self.request('/departments',dict(name='Department'))
        m=await self.request('/members',dict(name='Person',department_id=d['id']))
        gone=await self.request('/members/'+m['id'],dict(expected_version=1),method='DELETE')
        self.assertTrue(gone['deleted_at']);self.assertFalse(gone['active'])
        view=await self.request('/state');self.assertEqual(view['members'],[])
        self.assertEqual(view['deleted_members'][0]['id'],m['id'])
        await self.request('/members/'+m['id'],dict(name='Stale',department_id=d['id'],expected_version=1),method='PUT',expected=409)
        await self.request('/members/'+m['id']+'/restore',dict(expected_version=1),expected=409)
        restored=await self.request('/members/'+m['id']+'/restore',dict(expected_version=gone['version']))
        self.assertEqual(restored['id'],m['id']);self.assertFalse(restored['active']);self.assertIsNone(restored['deleted_at'])
        self.assertEqual((await self.request('/state'))['deleted_members'],[])
        r=Registry(self.config['state_dir'])
        try:
            events=[x[0] for x in r.db.execute('SELECT action FROM non1_audit WHERE resource=?',(m['id'],))]
            self.assertEqual(events,['member.saved','members.deleted','members.restored'])
            Organization(r);self.assertEqual(Organization(r).get('members',m['id'])['version'],3)
        finally:r.close()

    async def test_departments_block_even_inactive_references_and_restore_parent_first(self):
        parent=await self.request('/departments',dict(name='Parent'))
        child=await self.request('/departments',dict(name='Child',parent_id=parent['id'],active=False))
        result=await self.request('/departments/'+parent['id'],dict(expected_version=1),method='DELETE',expected=409)
        self.assertEqual(result['error'],'DEPARTMENT_DELETE_REFERENCED')
        gone=await self.request('/departments/'+child['id'],dict(expected_version=1),method='DELETE')
        deleted_parent=await self.request('/departments/'+parent['id'],dict(expected_version=1),method='DELETE')
        await self.request('/departments/'+child['id']+'/restore',dict(expected_version=gone['version']),expected=409)
        restored=await self.request('/departments/'+parent['id']+'/restore',dict(expected_version=deleted_parent['version']))
        self.assertFalse(restored['active'])
        await self.request('/departments/'+parent['id'],dict(name='Parent',active=True,expected_version=restored['version']),method='PUT')
        restored_child=await self.request('/departments/'+child['id']+'/restore',dict(expected_version=gone['version']))
        self.assertEqual(restored_child['parent_id'],parent['id']);self.assertFalse(restored_child['active'])
        m=await self.request('/members',dict(name='Inactive person',department_id=parent['id'],active=False))
        await self.request('/departments/'+parent['id'],dict(expected_version=4),method='DELETE',expected=409)
        self.assertTrue(m['id'])

    async def test_owner_and_department_history_references_cannot_be_deleted(self):
        e,d,m,_=await self.employee()
        headers=self.headers_for('a')
        self.assertEqual((await self.client.get('/api/os/runtime/identity',headers=headers)).status_code,200)
        for kind,row,code in [('members',m,'MEMBER_DELETE_REFERENCED'),('departments',d,'DEPARTMENT_DELETE_REFERENCED')]:
            result=await self.request('/'+kind+'/'+row['id'],dict(expected_version=1),method='DELETE',expected=409)
            self.assertEqual(result['error'],code)
        await self.request('/employees/'+e['id']+'/disable',dict(expected_version=1))
        # Disabled employees retain ownership/history; deleting the owner cannot bypass revocation.
        await self.request('/members/'+m['id'],dict(expected_version=1),method='DELETE',expected=409)
        self.assertEqual((await self.client.get('/api/os/runtime/identity',headers=headers)).status_code,401)

    async def test_delete_restore_and_recycle_bin_obey_role_and_department_scope(self):
        a=await self.request('/departments',dict(name='A'));b=await self.request('/departments',dict(name='B'))
        ma=await self.request('/members',dict(name='A person',department_id=a['id']))
        mb=await self.request('/members',dict(name='B person',department_id=b['id']))
        reader={'Authorization':'Bearer '+self.reader.read_text()}
        await self.request('/members/'+ma['id'],dict(expected_version=1),method='DELETE',headers=reader,expected=403)
        await self.request('/members/'+ma['id']+'/restore',dict(expected_version=1),headers=reader,expected=403)
        self.config['operators'][0]['department_ids']=[a['id']]
        for id in (mb['id'],'unknown'):
            await self.request('/members/'+id,dict(expected_version=1),method='DELETE',expected=403)
            await self.request('/members/'+id+'/restore',dict(expected_version=1),expected=403)
        await self.request('/departments/'+a['id'],dict(expected_version=1),method='DELETE',expected=403)
        await self.request('/departments/'+a['id']+'/restore',dict(expected_version=1),expected=403)
        gone=await self.request('/members/'+ma['id'],dict(expected_version=1),method='DELETE')
        self.assertEqual(len((await self.request('/state'))['deleted_members']),1)
        self.assertEqual((await self.request('/state',headers=reader))['deleted_members'],[])
        await self.request('/members/'+ma['id']+'/restore',dict(expected_version=gone['version']))
