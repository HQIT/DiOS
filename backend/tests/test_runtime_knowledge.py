"""Real object reads under source replacement, ACL changes and restore."""
import asyncio
import hashlib
import time
from unittest.mock import patch
import unittest

from app.runtime.database import Database
from app.runtime.recovery import backup_sqlite, restore_sqlite
from app.services.knowledge import ObjectKnowledgeProvider
from app.services.knowledge_providers import knowledge_provider
from app.services.task_console import TaskConsole
from app.services.object_access import ObjectReader
import test_runtime_object_access as fixtures


class KnowledgeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ObjectAccessTests.asyncSetUp
    asyncTearDown = fixtures.ObjectAccessTests.asyncTearDown
    save = fixtures.ObjectAccessTests.save
    headers_for = fixtures.ObjectAccessTests.headers_for
    publish = fixtures.ObjectAccessTests.publish
    set_policy = fixtures.ObjectAccessTests.set_policy
    path = fixtures.ObjectAccessTests.path

    async def change(self, key, ref=None, revision=0, **extra):
        body = {'expected_revision': revision, 'idempotency_key': key + ':' + str(revision),
                'state': 'active' if ref else 'deleted', 'object_ref': ref,
                'provenance': {'namespace': 'source', 'key': key, 'version': 'opaque-v1', 'locator': 'record/1'} if ref else None,
                **extra}
        return await self.client.put('/api/os/runtime/knowledge/sources/' + key, headers=self.headers, json=body)

    async def search(self, who='a', query='共同', **extra):
        return await self.client.post('/api/os/runtime/knowledge/search', headers=self.headers_for(who),
                                      json={'query': query, **extra})

    async def seeded(self):
        ref = await self.publish('source', '共同 中文🙂来源'.encode())
        await self.set_policy(ref, ['a'], key='a')
        response = await self.change('source', ref)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['operation_status'], 'applied')
        detail = await self.client.get('/api/os/runtime/knowledge/sources/source', headers=self.headers)
        self.assertEqual(detail.json()['object_ref'], ref)
        allowed = await self.client.get('/api/os/runtime/knowledge/sources/source', headers=self.headers_for('a'))
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json()['object_ref'], ref)
        inaccessible=await self.client.get('/api/os/runtime/knowledge/sources/source',headers=self.headers_for('b'))
        self.assertEqual(inaccessible.status_code, 404)
        return ref

    async def detail_after_download_check(self, change):
        original = ObjectReader.authorize
        async def checked(reader, value, action='object.read', **kwargs):
            await original(reader, value, action, **kwargs)
            if reader.console.principal is not None and action == 'object.download':
                await change()
        with patch.object(ObjectReader, 'authorize', checked):
            return await self.client.get('/api/os/runtime/knowledge/sources/source', headers=self.headers_for('a'))

    async def test_source_expires_during_authorization_by_database_time(self):
        ref = await self.seeded()
        expiry = time.time() + 60
        self.assertEqual((await self.change('source', ref, 1, expires_at=expiry)).status_code, 200)
        async def expire():
            self.enterContext(patch.object(self.db, 'now', return_value=expiry))
        response = await self.detail_after_download_check(expire)
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()['detail'], 'NOT_FOUND')

    async def test_source_replaced_or_removed_during_authorization(self):
        ref = await self.seeded()
        async def replace():
            self.assertEqual((await self.change('source', ref, 1)).status_code, 200)
        response = await self.detail_after_download_check(replace)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail'], 'KNOWLEDGE_VIEW_CHANGED')
        async def remove():
            self.assertEqual((await self.change('source', revision=2)).status_code, 200)
        response = await self.detail_after_download_check(remove)
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()['detail'], 'NOT_FOUND')

    async def test_two_subjects_same_query_exact_citations_and_no_authority_in_arguments(self):
        ref = await self.seeded()
        response = await self.search()
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()['items'][0]
        self.assertEqual(item['object_ref'], ref)
        raw = await self.client.get(self.path(ref) + '/download', headers=self.headers_for('a'))
        self.assertEqual(item['text'].encode(), raw.content)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual((await self.search('b')).json()['items'], [])
        self.assertEqual((await self.search(project_id='forged')).status_code, 422)
        self.assertEqual((await self.search(actor='forged')).status_code, 422)
        denied = await self.client.put('/api/os/runtime/knowledge/sources/source', headers=self.headers_for('a'),
                                       json={'expected_revision': 1, 'idempotency_key': 'self', 'state': 'deleted'})
        self.assertEqual(denied.status_code, 403)

    async def test_replace_delete_replay_and_revoke_leave_no_stale_content(self):
        ref = await self.seeded()
        self.assertEqual(len((await self.search()).json()['items']), 1)
        latest = await self.publish('v2', '共同 新版本'.encode(), object_id=ref['id'], expected_version=1)
        changed = await self.change('source', latest, 1)
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual((await self.search()).json()['items'], [])
        await self.set_policy(latest, ['b'], key='b')
        item = (await self.search('b')).json()['items'][0]
        self.assertEqual((item['object_ref'], item['source_revision']), (latest, 2))
        self.assertEqual((await self.change('source', revision=2)).status_code, 200)
        replay = await self.change('source', latest, 1)
        self.assertEqual(replay.json(), changed.json())
        self.assertEqual((await self.search('b')).json()['items'], [])
        await self.change('source', latest, 3)
        await self.set_policy(latest, [], revision=1, key='revoke')
        self.assertEqual((await self.search('b')).json()['items'], [])

    async def test_source_and_object_expiry_deletion(self):
        ref = await self.seeded()
        expiry = time.time() + 2
        response = await self.change('source', ref, 1, expires_at=expiry)
        self.assertEqual(response.status_code, 200, response.text)
        await asyncio.sleep(max(0, expiry - time.time()) + .1)
        self.assertEqual((await self.search()).json()['items'], [])
        await self.change('source', ref, 2)
        response = await self.client.post(self.path(ref) + '/delete', headers=self.headers,
            json={'expected_revision': 0, 'idempotency_key': 'delete-source-object', 'reason': 'test'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((await self.search()).json()['items'], [])

    async def test_mutation_during_storage_read_invalidates_response(self):
        await self.seeded()
        original = ObjectKnowledgeProvider.content
        async def changed(provider, ref):
            value = await original(provider, ref)
            response = await self.change('source', revision=1)
            self.assertEqual(response.status_code, 200)
            return value
        with patch.object(ObjectKnowledgeProvider, 'content', changed):
            response = await self.search()
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail'], 'KNOWLEDGE_VIEW_CHANGED')

    async def test_revocation_during_storage_read_filters_already_buffered_text(self):
        ref = await self.seeded()
        original = ObjectKnowledgeProvider.content
        async def revoked(provider, reference):
            value = await original(provider, reference)
            response = await self.set_policy(ref, [], revision=1, key='in-flight-revoke')
            self.assertEqual(response.status_code, 200)
            return value
        with patch.object(ObjectKnowledgeProvider, 'content', revoked):
            response = await self.search()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['items'], [])

    async def excerpts(self, ref, data, *spans, who='a', **extra):
        return await self.client.post('/api/os/runtime/knowledge/excerpts', headers=self.headers_for(who), json={
            'object_ref': ref, 'snapshot_id': 'sha256:' + hashlib.sha256(data).hexdigest(),
            'selectors': [dict(type='TextPositionSelector', start=start, end=end) for start, end in spans], **extra})

    async def test_excerpts_use_exact_authorized_snapshot_and_unicode_offsets(self):
        data = '共同 中文🙂来源'.encode()
        ref = await self.publish('excerpt', data)
        await self.set_policy(ref, ['a'])
        response = await self.excerpts(ref, data, (3, 6), (5, 7))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'object_ref': ref, 'snapshot_id': 'sha256:' + hashlib.sha256(data).hexdigest(),
                                           'excerpts': ['中文🙂', '🙂来']})
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual((await self.excerpts(ref, data, (0, 1), who='b')).status_code, 404)
        changed = await self.excerpts(ref, b'other', (0, 1))
        self.assertEqual((changed.status_code, changed.json()['detail']), (409, 'KNOWLEDGE_VIEW_CHANGED'))
        for spans in [(), ((0, 1),) * 21, ((-1, 1),), ((1, 1),), ((0, 9),), ((True, 2),), (('0', 1),), ((0, 1.0),)]:
            with self.subTest(spans=spans):
                self.assertEqual((await self.excerpts(ref, data, *spans)).status_code, 422)
        for extra in [{'snapshot_id': 'bad'}, {'query': 'x'}, {'object_ref': dict(ref, version=True)}]:
            with self.subTest(extra=extra):
                self.assertEqual((await self.excerpts(ref, data, (0, 1), **extra)).status_code, 422)

    async def test_excerpts_bound_total_utf8_bytes(self):
        data = ('中' * 200000).encode()
        ref = await self.publish('large', data)
        await self.set_policy(ref, ['a'])
        response = await self.excerpts(ref, data, (0, 200000), (0, 200000))
        self.assertEqual((response.status_code, response.json()['detail']), (409, 'KNOWLEDGE_EXCERPTS_TOO_LARGE'))

    async def test_excerpts_recheck_read_and_download_after_buffering(self):
        data = b'content'
        original = ObjectKnowledgeProvider.content
        for remaining in ('object.read', 'object.download'):
            with self.subTest(remaining=remaining):
                ref = await self.publish(remaining, data)
                await self.set_policy(ref, ['a'], key=remaining)

                async def revoked(provider, reference):
                    value = await original(provider, reference)
                    response = await self.set_policy(ref, ['a'], revision=1, key='only:' + remaining, actions=[remaining])
                    self.assertEqual(response.status_code, 200, response.text)
                    return value

                with patch.object(ObjectKnowledgeProvider, 'content', revoked):
                    response = await self.excerpts(ref, data, (0, 1))
                self.assertEqual(response.status_code, 404, response.text)

    async def test_excerpts_reject_corrupt_storage(self):
        data = b'content'
        ref = await self.publish('corrupt', data)
        await self.set_policy(ref, ['a'])
        self.console.provider.path(hashlib.sha256(data).hexdigest()).write_bytes(b'altered')
        response = await self.excerpts(ref, data, (0, 1))
        self.assertEqual((response.status_code, response.json()['detail']), (409, 'ARTIFACT_DIGEST_MISMATCH'))

    async def test_concurrent_replacement_cas_and_restore_keep_source_history(self):
        ref = await self.seeded()
        responses = await asyncio.gather(self.change('source', ref, 1, idempotency_key='race1'),
                                          self.change('source', ref, 1, idempotency_key='race2'))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        await asyncio.to_thread(backup_sqlite, self.db.engine.url.render_as_string(hide_password=False),
                                self.console.provider.root, self.root / 'backup')
        await restore_sqlite(self.root / 'backup', self.root / 'restored')
        db = Database('sqlite+aiosqlite:///' + str(self.root / 'restored/state.sqlite'))
        console = TaskConsole(db, 'one', self.profiles, self.root / 'restored/objects', policy=self.console.policy)
        try:
            result = await knowledge_provider(console).search('共同')
            self.assertEqual(result['items'][0]['object_ref'], ref)
            self.assertEqual(result['items'][0]['source_revision'], 2)
        finally:
            console.provider.close()
            await db.close()

    async def test_failed_receipt_insert_rolls_back_binding_then_retry_applies_once(self):
        from sqlalchemy import select
        from app.runtime.database import _BufferedConnection
        from app.runtime.knowledge_schema import receipts
        ref = await self.seeded()
        original = _BufferedConnection.execute
        injected = []

        async def fail_receipt(connection, statement, *args, **kwargs):
            if getattr(statement, 'is_insert', False) and statement.table.name == receipts.name:
                injected.append(statement.table.name)
                raise OSError('injected receipt write failure')
            return await original(connection, statement, *args, **kwargs)

        with patch.object(_BufferedConnection, 'execute', fail_receipt):
            failed = await self.change('source', revision=1)
        self.assertEqual(injected, [receipts.name], failed.text)
        self.assertNotEqual(failed.status_code, 200, failed.text)
        current = await self.client.get('/api/os/runtime/knowledge/sources/source', headers=self.headers)
        self.assertEqual((current.json()['state'], current.json()['revision']), ('active', 1))
        self.assertEqual((await self.search()).json()['items'][0]['object_ref'], ref)
        async with self.db.read('one') as connection:
            self.assertIsNone((await connection.execute(select(receipts).where(receipts.c.key == 'source:1'))).first())
        applied = await self.change('source', revision=1)
        self.assertEqual(applied.status_code, 200, applied.text)
        # Simulate an acknowledgement lost after commit: resend the original request.
        replay = await self.change('source', revision=1)
        self.assertEqual(replay.json(), applied.json())
        self.assertEqual((await self.search()).json()['items'], [])
        current = await self.client.get('/api/os/runtime/knowledge/sources/source', headers=self.headers)
        self.assertEqual((current.json()['state'], current.json()['revision']), ('deleted', 2))

    async def test_out_of_order_update_and_key_collision_do_not_resurrect_source(self):
        ref = await self.seeded()
        self.assertEqual((await self.change('source', revision=1)).status_code, 200)
        stale = await self.change('source', ref, 1, idempotency_key='late-unseen-update')
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()['detail'], 'VERSION_CONFLICT')
        collision = await self.change('source', ref, 2, idempotency_key='source:1')
        self.assertEqual(collision.status_code, 409, collision.text)
        self.assertEqual(collision.json()['detail'], 'IDEMPOTENCY_CONFLICT')
        self.assertEqual((await self.change('source', ref)).json()['revision'], 1)
        self.assertEqual((await self.search()).json()['items'], [])
        current = await self.client.get('/api/os/runtime/knowledge/sources/source', headers=self.headers)
        self.assertEqual((current.json()['state'], current.json()['revision']), ('deleted', 2))

    async def test_corrupt_content_is_error_and_revoked_identity_cannot_query(self):
        ref = await self.seeded()
        item = (await self.search()).json()['items'][0]
        path = self.console.provider.path(item['descriptor']['digest'].removeprefix('sha256:'))
        original = path.read_bytes()
        path.write_bytes(b'corrupted storage')
        failed = await self.search()
        self.assertNotEqual(failed.status_code, 200)
        self.assertEqual(failed.json()['detail'], 'ARTIFACT_DIGEST_MISMATCH')
        path.write_bytes(original)
        self.assertEqual((await self.search()).json()['items'][0]['object_ref'], ref)
        self.directory['principals']['a']['enabled'] = False
        self.save()
        self.assertEqual((await self.search()).status_code, 401)
