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

    async def published(self):
        for k in ('a', 'b'):
            self.directory['principals'][k]['object_publication'] = {'max_bytes': 20}
        self.save()
        response = await self.send()
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def receipt(self, actor='a', key='upload'):
        return await self.client.post('/api/os/runtime/objects/files/publication',
            headers=self.headers_for(actor), json=dict(idempotency_key=key))

    async def dispose(self, ref, headers=None, **changes):
        body = dict(publisher_id='a', publication_key='upload', external_references_clear=True,
                    expected_revision=0, idempotency_key='cleanup', reason='unregistered')
        return await self.client.post(self.path(ref).replace('/file/', '/files/') + '/delete-publication',
            headers=headers or self.headers, json={**body, **changes})

    async def test_receipt_requires_original_publisher_and_current_access(self):
        value = await self.published()
        with patch.object(self.console.provider, 'put', side_effect=AssertionError):
            result = await self.receipt()
        self.assertEqual(result.json(), dict(value, lifecycle_revision=0, blockers=[]))
        self.assertEqual(result.headers['cache-control'], 'no-store')
        self.assertEqual((await self.receipt('b')).status_code, 404)
        other = (await self.send('b')).json()
        self.assertEqual((await self.receipt('b')).json()['ref'], other['ref'])
        self.assertNotEqual(other['ref'], value['ref'])
        self.assertEqual((await self.dispose(value['ref'], publisher_id='b')).status_code, 409)
        await fixtures.ObjectAccessTests.set_policy(self, value['ref'], [], revision=1)
        self.assertEqual((await self.receipt()).status_code, 404)
        self.assertEqual((await self.dispose(value['ref'])).status_code, 404)
        del self.directory['principals']['a']['object_publication']
        self.save()
        self.assertEqual((await self.receipt()).status_code, 403)

    async def test_conditional_tombstone_exact_binding_replay_and_no_unlink(self):
        value = await self.published()
        ref = value['ref']
        later = (await self.send(object_id=ref['id'], expected_version=1, idempotency_key='v2')).json()
        self.assertEqual((await self.dispose(ref, self.headers_for('a'))).status_code, 403)
        self.assertEqual((await self.dispose(ref, external_references_clear=False)).status_code, 409)
        self.assertEqual((await self.dispose(ref, external_references_clear='true')).status_code, 422)
        self.assertEqual((await self.dispose(ref, publication_key='v2')).status_code, 409)
        self.assertEqual((await self.dispose(ref, expected_revision=1)).status_code, 409)
        with patch('pathlib.Path.unlink', side_effect=AssertionError):
            done = await self.dispose(ref)
        self.assertEqual(done.json()['state'], 'deleted')
        self.assertEqual((await self.dispose(ref)).json(), done.json())
        self.assertEqual((await self.dispose(ref, publication_key='v2')).status_code, 409)
        self.assertEqual((await self.receipt()).status_code, 404)
        self.assertEqual((await self.receipt(key='v2')).json()['ref'], later['ref'])

    async def test_reference_changes_after_lookup_block_disposal(self):
        import time
        from test_runtime_knowledge import KnowledgeTests

        ref = (await self.published())['ref']
        self.assertEqual((await self.receipt()).json()['blockers'], [])
        granted = await fixtures.ObjectAccessTests.set_policy(self, ref, ['a', 'b'], revision=1)
        self.assertEqual(granted.status_code, 200)
        self.assertEqual((await self.receipt()).json()['blockers'], ['other_grant'])
        self.assertEqual((await self.dispose(ref)).status_code, 409)
        await fixtures.ObjectAccessTests.set_policy(self, ref, ['a'], revision=2, key='restore')
        self.assertEqual((await KnowledgeTests.change(self, 'source', ref)).status_code, 200)
        self.assertEqual((await self.receipt()).json()['blockers'], ['knowledge_source'])
        self.assertEqual((await self.dispose(ref)).status_code, 409)
        self.assertEqual((await KnowledgeTests.change(self, 'source', revision=1)).status_code, 200)
        other = (await self.send(idempotency_key='other')).json()['ref']
        link = await self.client.post('/api/os/runtime/objects/relations', headers=self.headers,
            json=dict(source=other, relation='associated_with', target=ref))
        self.assertEqual(link.status_code, 200, link.text)
        for key in ['upload', 'other']:
            self.assertEqual((await self.receipt(key=key)).json()['blockers'], ['relation'])
        self.assertEqual((await self.dispose(ref)).status_code, 409)
        retained = await self.client.put(self.path(ref)+'/retention', headers=self.headers,
            json=dict(expected_revision=0, idempotency_key='retain', retain_until=time.time()+300))
        self.assertEqual(retained.status_code, 200)
        preview = (await self.receipt()).json()
        self.assertEqual(preview['lifecycle_revision'], 1)
        self.assertIn('retention', preview['blockers'])
        self.assertEqual((await self.dispose(ref, expected_revision=1)).json()['detail'], 'OBJECT_RETENTION_ACTIVE')

    async def test_deletion_between_read_and_source_commit_prevents_binding(self):
        from app.services.knowledge import ObjectKnowledgeProvider
        from test_runtime_knowledge import KnowledgeTests

        ref = (await self.published())['ref']
        original = ObjectKnowledgeProvider.content

        async def dispose_after_read(provider, target):
            content = await original(provider, target)
            self.assertEqual((await self.dispose(ref)).status_code, 200)
            return content

        with patch.object(ObjectKnowledgeProvider, 'content', dispose_after_read):
            self.assertEqual((await KnowledgeTests.change(self, 'source', ref)).status_code, 404)

    async def test_publisher_revocation_during_disposal_blocks_tombstone(self):
        from app.runtime.file_publication import inspect_publication

        ref = (await self.published())['ref']

        async def revoke(*args):
            receipt = await inspect_publication(*args)
            del self.directory['principals']['a']['object_publication']
            self.save()
            return receipt

        with patch('app.runtime.file_publication.inspect_publication', revoke):
            self.assertEqual((await self.dispose(ref)).status_code, 403)
        current = await self.client.get(self.path(ref)+'/lifecycle', headers=self.headers)
        self.assertEqual(current.json()['state'], 'active')
