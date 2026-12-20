import json
import unittest
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import AsyncMock, Mock, patch
from app.runtime.authorization import WorkAuthorizationContext
from app.runtime.store import digest
from app.runtime.tool_catalog import FileToolCatalog
from app.runtime.tool_invocations import ToolInvocations

import test_runtime_knowledge as fixtures
from app.services.knowledge import ObjectKnowledgeProvider
from app.services.knowledge_index import IndexJobs
from app.runtime.database import RuntimeErrorCode


class IndexJobTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.KnowledgeTests.asyncSetUp
    asyncTearDown = fixtures.KnowledgeTests.asyncTearDown
    save = fixtures.KnowledgeTests.save
    headers_for = fixtures.KnowledgeTests.headers_for
    publish = fixtures.KnowledgeTests.publish
    set_policy = fixtures.KnowledgeTests.set_policy
    path = fixtures.KnowledgeTests.path
    change = fixtures.KnowledgeTests.change
    url = '/api/os/runtime/knowledge/index-jobs'

    async def prepare(self):
        ref = await fixtures.KnowledgeTests.seeded(self)
        self.input_catalog.write_text(json.dumps(dict(version=1, inputs=[], dynamic_inputs=True,
                                                      schema={'type':'object'}, requires_e2ag=True)))
        version = (await self.console._registrations())[0]['view']['profile_digest']
        self.target = dict(source_id='source', source_revision=1, object_ref=ref,
                           profile_ref=dict(id='review', version=version))
        self.body = dict(target=self.target, idempotency_key='first')
        self.backend = AsyncMock()
        self.backend.resolve.return_value = self.target
        self.backend.head.return_value = (None, None, None)
        self.enterContext(patch.object(ObjectKnowledgeProvider, 'index_backend', self.backend, create=True))
        self.auth = self.headers_for('a')

    async def submit(self):
        response = await self.client.post(self.url, headers=self.auth, json=self.body)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_default_and_forged_fields(self):
        r = await self.client.get('/api/os/runtime/knowledge/capabilities', headers=self.headers_for('a'))
        self.assertNotIn('index.submit', r.json()['operations'])
        await self.prepare()
        r = await self.client.post(self.url, headers=self.auth, json=dict(self.body, receipt={}))
        self.assertEqual(r.status_code, 422)
        for auth in (self.headers, self.headers_for('b')):
            r = await self.client.post(self.url, headers=auth, json=self.body)
            self.assertGreaterEqual(r.status_code, 400)
        self.backend.reserve.assert_not_awaited()

    async def test_managed_run_replay_status_and_cancel(self):
        await self.prepare()
        target = await self.client.post('/api/os/runtime/knowledge/index-target', headers=self.auth,
                                        json=self.target['object_ref'])
        self.assertEqual(target.json()['target'], self.target)
        job = await self.submit()
        self.assertEqual(job['state'], 'queued')
        self.assertEqual(job['operation_id'], (await self.submit())['operation_id'])
        self.backend.reserve.assert_awaited_once()
        path = self.url + '/' + job['operation_id']
        self.assertEqual((await self.client.get(path, headers=self.headers_for('b'))).status_code, 404)
        cancel = dict(operation_id=job['operation_id'], expected_version=job['version'])
        r = await self.client.post(path+'/cancel', headers=self.auth, json=cancel)
        self.assertEqual(r.json()['state'], 'cancelled', r.text)
        self.assertGreaterEqual((await self.client.post(path+'/cancel', headers=self.auth, json=cancel)).status_code, 400)

    async def build(self, allow_publish=True):
        await self.prepare()
        spec = dict(transport='mcp-http', url='https://example.invalid', name='build', approval_required=False,
                    input_schema={'type':'object'}, result_schema={'type':'object'})
        grant = dict(action='knowledge.index.build', resource_kind='mcp_tool', resource_id='index',
                     resource_version=digest(spec), constraint_revision='test-policy')
        grants = [grant, dict(grant, action='knowledge.index.publish')] if allow_publish else [grant]
        policy = json.loads(self.policy.path.read_text())
        for layer in policy['profiles']['review']['permissions'].values():
            layer.extend(grants)
        self.policy.path.write_text(json.dumps(policy))
        self.directory['principals']['a']['profiles']['review']['permissions'].extend(grants)
        self.save()
        catalog = self.root/'tools.json'
        catalog.write_text(json.dumps(dict(version=1, tools={'build':dict(spec, enabled=True, permission=grant)})))
        store = self.console.store
        transport = Mock()
        transport.open.return_value = nullcontext(AsyncMock(call=AsyncMock(return_value={'content':[]})))
        gate = ToolInvocations(store, self.policy, FileToolCatalog(catalog), self.console.provider, transport)
        run_id = (await self.submit())['run_id']
        await store.register_worker('worker', 'instance', 'host', 123)
        a = await store.claim('worker', 'instance')
        args = run_id, a['id'], 'worker', 'instance', a['epoch']
        data = (await store.get(run_id))['input']
        ctx = WorkAuthorizationContext('one', *args, a['authorization_epoch'], None, data['work_authorization_ref'])
        await self.verifier(ctx, 'execute')
        await store.report(*args, 1, 'preparing')
        await store.report(*args, 2, 'creating_session')
        await self.verifier(replace(ctx, session_id='session'), 'execute')
        await store.report(*args, 3, 'waiting_model', session_id='session')
        call = await gate.request(run_id, a['id'], 'session', 'build', {'target':self.target}, 'request')
        await gate.dispatch(run_id, call['id'], call['version'])
        provider = ObjectKnowledgeProvider(self.console.for_principal(data['principal']))
        jobs = IndexJobs(provider)
        self.backend.head.return_value = (data['transport_binding']['ticket'], 'old', 'old')
        obj = await provider.reader.get(self.target['object_ref'])
        self.backend.verification.return_value = dict(target=self.target, digest=obj['descriptor']['digest'],
            attempt_id=a['id'], invocation_id=call['id'], generation_id='new', complete=True, queryable=True)
        version = (await jobs.status(run_id))['version']
        return jobs, (gate, run_id, version, call['id'], 'new', 'proof')

    async def test_verified_switch_is_single_use_and_cas_guarded(self):
        jobs, args = await self.build()
        proof = self.backend.verification.return_value
        proof['queryable'] = False
        with self.assertRaisesRegex(RuntimeErrorCode, 'INVALID_INDEX_VERIFICATION'):
            await jobs.publish_verified(*args)
        proof['queryable'] = True
        ticket, old, _ = self.backend.head.return_value
        self.backend.head.return_value = (ticket, old, 'other')
        with self.assertRaises(RuntimeErrorCode):
            await jobs.publish_verified(*args)
        self.backend.head.return_value = (ticket, old, old)
        receipt = await jobs.publish_verified(*args)
        self.assertEqual(receipt, await jobs.publish_verified(*args))
        self.backend.activate.assert_awaited_once()
        status = await jobs.status(args[1])
        self.assertEqual(status['receipt'], receipt)
        with self.assertRaises(RuntimeErrorCode):
            await jobs.status(args[1], cancel_version=status['version'])

    async def test_build_permission_does_not_grant_publish(self):
        jobs, args = await self.build(False)
        with self.assertRaises(RuntimeErrorCode):
            await jobs.publish_verified(*args)
        self.backend.activate.assert_not_awaited()

    async def test_cancel_wins_before_publication(self):
        jobs, args = await self.build()
        self.assertEqual((await jobs.status(args[1], cancel_version=args[2]))['state'], 'cancel_requested')
        with self.assertRaises(RuntimeErrorCode):
            await jobs.publish_verified(*args)
        self.backend.activate.assert_not_awaited()
