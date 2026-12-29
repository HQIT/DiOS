"""Principal lifecycle contract, scoped management and durable recovery."""
import copy
import asyncio
import unittest
from unittest.mock import patch
from sqlalchemy import select
from app.api.os import application_contracts
from app.runtime.database import Database
from app.runtime.principal_admin_schema import receipts
from app.runtime.principal_updates import publish, update
from app.runtime.store import RuntimeStore, digest
from app.runtime.work_auth_schema import work
import test_runtime_principals as fixtures

class PrincipalLifecycleTests(unittest.IsolatedAsyncioTestCase):
    save=fixtures.PrincipalTests.save
    headers_for=fixtures.PrincipalTests.headers_for
    submit_as=fixtures.PrincipalTests.submit_as
    asyncTearDown=fixtures.PrincipalTests.asyncTearDown
    async def asyncSetUp(self):
        await fixtures.PrincipalTests.asyncSetUp(self)
        self.app.include_router(application_contracts.router,prefix='/api/os')
        self.directory['principals']['b'].update(profiles={},objects={},principal_management={'a':['principal.read','principal.set_enabled']})
        self.save()
    def body(self,**changes):
        return dict(dict(enabled=False,expected_revision=1,expected_scope='one',expected_issuer='fixture:issuer',idempotency_key='stop-a'),**changes)
    async def put(self,body=None,caller='b',target='a',expected=200):
        r=await self.client.put('/api/os/runtime/principals/'+target+'/enabled',headers=self.headers_for(caller),json=body or self.body())
        self.assertEqual(r.status_code,expected,r.text);return r.json()

    async def test_scoped_projection_authentication_and_strict_enable_contract(self):
        route='/api/os/runtime/principals/a'
        r=await self.client.get(route,headers=self.headers_for('b'));self.assertEqual(r.status_code,200,r.text)
        self.assertEqual(set(r.json()),{'issuer','scope','principal_id','revision','enabled','profiles'})
        for headers,status in [({},401),(self.headers,403),(self.headers_for('a'),403),(self.headers_for('c'),403)]:
            r=await self.client.get(route,headers=headers);self.assertEqual(r.status_code,status,r.text)
        for target in ('b','c','missing'):await self.put(target=target,expected=403)
        for body in (self.body(enabled='false'),self.body(profiles={}),self.body(tokens=[]),self.body(expected_revision=0)):
            await self.put(body,expected=422)
        for body in (self.body(expected_scope='other'),self.body(expected_issuer='other')):await self.put(body,expected=403)
        self.directory['principals']['b']['principal_management']['a']=['principal.read'];self.save()
        await self.put(expected=403)
        self.assertEqual(self.directory['principals']['a']['revision'],1)

    async def test_dedicated_cannot_manage_or_be_managed(self):
        await self.put()
        for purpose in ("application", "operator"):
            fixtures.dedicated(self.directory["principals"]["c"], purpose)
            self.save()
            before = self.identities.read_bytes()
            await self.put(target="c", expected=403)
            await self.put(caller="c", expected=401)
            for caller, target, status in [("c", "a", 401), ("b", "c", 403)]:
                result = await self.client.get("/api/os/runtime/principals/" + target,
                                               headers=self.headers_for(caller))
                self.assertEqual(result.status_code, status)
            self.assertEqual(self.identities.read_bytes(), before)

    async def test_receipt_retry_restart_and_later_revision_conflict(self):
        original=copy.deepcopy(self.directory['principals']['a'])
        first=await self.put();self.assertEqual(first['revision'],2)
        self.assertEqual(await self.put(),first)
        from app.runtime.recovery import backup_sqlite,restore_sqlite
        objects=self.root/'backup-objects';objects.mkdir()
        bundle=self.root/'backup';target=self.root/'restored'
        await asyncio.to_thread(backup_sqlite,str(self.console.db.engine.url),objects,bundle)
        await restore_sqlite(bundle,target)
        db=Database('sqlite+aiosqlite:///'+str(target/'state.sqlite'))
        try:
            await db.migrate()
            body=dict(principal_id='a',**{k:v for k,v in self.body().items() if k!='idempotency_key'})
            replay=await update(RuntimeStore(db,'one'),self.identities,'a',1,{'enabled':False},administration=dict(actor='b',key='stop-a',request=body,request_digest=digest(body)))
            self.assertEqual(replay,first)
            async with db.read('one') as c:
                records=(await c.execute(select(receipts))).mappings().all()
                self.assertEqual(len(records),1);self.assertEqual(records[0]['actor'],'b')
        finally:await db.close()
        await self.put(self.body(expected_revision=2,enabled=True),expected=409)
        await self.put(self.body(expected_revision=2,enabled=True,idempotency_key='enable-a'))
        await self.put(expected=409)
        from app.runtime.principals import FilePrincipals
        current=FilePrincipals(self.identities).document()['principals']['a']
        for key in ('profiles','tokens','expires_at','subject','actor'):self.assertEqual(current[key],original[key])
        self.assertEqual(current['revision'],3)

    async def test_publish_before_commit_failure_is_fail_closed_and_repaired(self):
        await self.submit_as('a')
        def interrupted(*args):publish(*args);raise OSError('commit interruption fixture')
        with patch('app.runtime.principal_updates.publish',side_effect=interrupted):await self.put(expected=503)
        identity=await self.client.get('/api/os/runtime/identity',headers=self.headers_for('a'));self.assertEqual(identity.status_code,401)
        receipt=await self.put();self.assertTrue(receipt['already_published']);self.assertEqual(receipt['direct_work_revoked'],1)
        async with self.console.db.read('one') as c:
            self.assertEqual((await c.execute(select(work.c.state))).scalar_one(),'revoked')
            self.assertEqual(len((await c.execute(select(receipts))).all()),1)

    async def test_interrupted_enable_retries_without_advancing_revision(self):
        await self.put()
        body=self.body(enabled=True,expected_revision=2,idempotency_key='enable-a')
        def interrupted(*args):publish(*args);raise OSError('commit interruption fixture')
        with patch('app.runtime.principal_updates.publish',side_effect=interrupted):
            await self.put(body,expected=503)
        identity=await self.client.get('/api/os/runtime/identity',headers=self.headers_for('a'))
        self.assertEqual(identity.status_code,200)
        receipt=await self.put(body)
        self.assertTrue(receipt['already_published'])
        self.assertEqual(receipt['revision'],3)
        self.assertEqual(await self.put(body),receipt)
        async with self.console.db.read('one') as c:
            self.assertEqual(len((await c.execute(select(receipts))).all()),2)

    async def test_manager_revoked_at_transaction_boundary_cannot_write(self):
        import app.api.os.runtime_principals as api
        original=api.authorize;calls=0
        async def expire(*args):
            nonlocal calls
            calls+=1
            if calls==3:
                self.directory['principals']['b']['enabled']=False;self.save()
            return await original(*args)
        with patch.object(api,'authorize',side_effect=expire):await self.put(expected=401)
        from app.runtime.principals import FilePrincipals
        self.assertEqual(FilePrincipals(self.identities).document()['principals']['a']['revision'],1)
