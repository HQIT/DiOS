import base64
import unittest
from unittest.mock import patch
import test_runtime_object_access as fixtures

class PublicationTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.ObjectAccessTests.asyncSetUp
    asyncTearDown=fixtures.ObjectAccessTests.asyncTearDown
    save=fixtures.ObjectAccessTests.save
    headers_for=fixtures.ObjectAccessTests.headers_for
    path=fixtures.ObjectAccessTests.path
    async def send(self,k='a',**changes):
        body=dict(content_base64=base64.b64encode(b'hello').decode(),idempotency_key='upload');body.update(changes)
        return await self.client.post('/api/os/runtime/objects/files',headers=self.headers_for(k),json=body)
    async def test_restricted_publish_replay_read_and_cross_principal_version_denial(self):
        self.assertEqual((await self.send()).status_code,403)
        for k in ['a','b']:self.directory['principals'][k]['object_publication']={'max_bytes':20}
        self.save()
        a=await self.send();self.assertEqual(a.status_code,200,a.text)
        self.assertEqual((await self.send()).json(),a.json())
        ref=a.json()['ref'];path=self.path(ref)
        self.assertEqual((await self.client.get(path+'/download',headers=self.headers_for('a'))).content,b'hello')
        self.assertEqual((await self.client.get(path,headers=self.headers_for('b'))).status_code,404)
        b=await self.send('b');self.assertNotEqual(b.json()['ref'],ref)
        self.assertEqual((await self.send('b',object_id=ref['id'],expected_version=1)).status_code,404)
        v=await self.send(object_id=ref['id'],expected_version=1,idempotency_key='v2');self.assertEqual(v.json()['ref']['version'],2)
        self.assertEqual((await self.send(content_base64=base64.b64encode(b'x'*21).decode())).status_code,403)
    async def test_revocation_during_storage_leaves_no_published_version(self):
        self.directory['principals']['a']['object_publication']={'max_bytes':20};self.save()
        original=self.console.provider.put
        def revoke(*args,**kwargs):
            blob=original(*args,**kwargs)
            self.directory['principals']['a']['tokens'][0]['enabled']=False;self.save()
            return blob
        with patch.object(self.console.provider,'put',revoke):
            response=await self.send()
        self.assertIn(response.status_code,[401,403],response.text)
        from sqlalchemy import select,func
        from app.runtime.object_schema import contents
        async with self.console.db.read('one') as c:
            self.assertEqual((await c.execute(select(func.count()).select_from(contents))).scalar(),0)

    async def test_acl_revocation_during_version_write_blocks_new_version(self):
        import asyncio,threading
        self.directory['principals']['a']['object_publication']={'max_bytes':20};self.save()
        first=await self.send();ref=first.json()['ref']
        original=self.console.provider.put;entered=threading.Event();release=threading.Event()
        def paused(*args,**kwargs):
            result=original(*args,**kwargs);entered.set();release.wait(5);return result
        with patch.object(self.console.provider,'put',paused):
            pending=asyncio.create_task(self.send(object_id=ref['id'],expected_version=1,idempotency_key='new-version'))
            self.assertTrue(await asyncio.to_thread(entered.wait,5))
            try:
                revoked=await self.client.put(self.path(ref)+'/policy',headers=self.headers,json=dict(grants=[],expected_revision=1,idempotency_key='revoke'))
                self.assertEqual(revoked.status_code,200,revoked.text)
            finally:release.set()
            self.assertEqual((await pending).status_code,403)
        from app.runtime.objects import Objects
        page=await Objects(self.console.db,'one').versions('file',ref['id'])
        self.assertEqual(len(page['items']),1)
