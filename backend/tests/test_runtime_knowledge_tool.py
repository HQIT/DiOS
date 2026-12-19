"""Real dispatch, object ACL and citation receipts, with no network or model."""
from dataclasses import replace
import hashlib
import json
import unittest
from unittest.mock import patch

import test_runtime_knowledge as knowledge
import test_runtime_principals as principals
from app.config import settings
from app.runtime.authorization import WorkAuthorizationContext
from app.runtime.database import RuntimeErrorCode
from app.runtime.store import digest
from app.runtime.tool_catalog import FileApprovers, FileToolCatalog
from app.runtime.tool_invocations import ToolInvocations
from app.runtime.worker_tool_channel import WorkerToolChannel
from app.services.knowledge import ObjectKnowledgeProvider
from app.services.knowledge_tool import INPUT_SCHEMA


class ScopedSearchTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = knowledge.KnowledgeTests.asyncSetUp
    asyncTearDown = knowledge.KnowledgeTests.asyncTearDown
    save = knowledge.KnowledgeTests.save
    headers_for = knowledge.KnowledgeTests.headers_for
    publish = knowledge.KnowledgeTests.publish
    set_policy = knowledge.KnowledgeTests.set_policy
    path = knowledge.KnowledgeTests.path
    change = knowledge.KnowledgeTests.change
    submit_as = principals.PrincipalTests.submit_as

    async def prepare(self, who='a'):
        self.text = 'ß🙂中文共同共同' + '字' * 160 + '共同末尾'
        self.ref = await self.publish('manual', self.text.encode())
        await self.set_policy(self.ref, ['a'])
        self.assertEqual((await self.change('manual', self.ref)).status_code, 200)
        self.args = dict(query='共同', read_mode='direct', source_limit=1, passages_per_source=2,
                         sources=[dict(source_id='manual', source_revision=1, object_ref=self.ref)])
        spec = dict(transport='knowledge-local', name='search_scoped', input_schema=INPUT_SCHEMA,
                    approval_required=True, result_schema={'type': 'object', 'required': ['content']})
        permission = dict(action='knowledge.search', resource_kind='mcp_tool', resource_id='knowledge/scoped',
                          resource_version=digest(spec), constraint_revision='test-policy')
        policy = json.loads(self.policy.path.read_text())
        for layer in policy['profiles']['review']['permissions'].values():
            layer.append(permission)
        self.policy.path.write_text(json.dumps(policy))
        self.directory['principals'][who]['profiles']['review']['permissions'].append(permission)
        self.save()
        catalog = self.root / 'tools.json'
        catalog.write_text(json.dumps(dict(version=1, tools={'search': dict(spec, enabled=True, permission=permission)})))
        approvers = self.root / 'approvers.json'
        approvers.write_text(json.dumps(dict(version=1, approvers=[dict(enabled=True, subject='independent',
            token_sha256=hashlib.sha256(b'fixture').hexdigest(), scopes=['one'], tools=['search'])])))
        store = self.console.store
        self.gate = ToolInvocations(store, self.policy, FileToolCatalog(catalog), self.console.provider,
                                    None, FileApprovers(approvers))
        self.run_id = (await self.submit_as(who))['id']
        await store.register_worker('worker', 'instance', 'host', 123)
        a = await store.claim('worker', 'instance')
        self.attempt_id = a['id']
        binding = self.run_id, a['id'], 'worker', 'instance', a['epoch']
        run = await store.get(self.run_id)
        ctx = WorkAuthorizationContext('one', *binding, a['authorization_epoch'], None,
                                       run['input']['work_authorization_ref'])
        await self.verifier(ctx, 'execute')
        await store.report(*binding, 1, 'preparing')
        await store.report(*binding, 2, 'creating_session')
        await self.verifier(replace(ctx, session_id='session'), 'execute')
        await store.report(*binding, 3, 'waiting_model', session_id='session')
        self.binding = binding

    async def request(self, key='search'):
        return await self.gate.request(self.run_id, self.attempt_id, 'session', 'search', self.args, key)

    async def execute(self, call):
        iid = call['id']
        approved = await self.gate.decide(self.run_id, iid, call['version'], 'approved', 'fixture')
        item = await self.gate.dispatch(self.run_id, iid, approved['version'])
        self.assertIn(item['state'], ('succeeded', 'failed'), item)
        self.assertEqual(item['approval_state'], 'consumed')
        self.assertEqual(item['result_object_ref']['kind'], 'artifact')
        result = json.loads(b''.join(self.console.provider.read(item['result_key'])))
        self.assertEqual(result['isError'], item['state'] == 'failed')
        content = result['content'][0]['text']
        return content if result['isError'] else json.loads(content)

    async def test_only_requested_source_and_unicode_positions(self):
        await self.prepare()
        for n in range(20):
            self.assertEqual((await self.change(f'a{n}', self.ref)).status_code, 200)
        call = await self.request()
        with self.assertRaisesRegex(RuntimeErrorCode, 'TOOL_APPROVAL_REQUIRED'):
            await self.gate.dispatch(self.run_id, call['id'], call['version'])
        with patch.object(ObjectKnowledgeProvider, 'snapshot', side_effect=AssertionError('global scan')):
            receipt = await self.execute(call)
        self.assertEqual(receipt['receipt_id'], call['id'])
        source, = receipt['items']
        self.assertEqual(source['source_id'], 'manual')
        self.assertEqual(source['object_ref'], self.ref)
        self.assertEqual(source['snapshot_id'], 'sha256:' + hashlib.sha256(self.text.encode()).hexdigest())
        first, second = source['passages']
        for passage in (first, second):
            s = passage['selector']
            self.assertEqual(self.text[s['start']:s['end']], passage['text'])
            self.assertIn('共同', passage['text'])
        self.assertTrue(second['text'].endswith('末尾'))

    async def test_wrong_principal_cannot_read(self):
        await self.prepare('b')
        self.assertEqual(await self.execute(await self.request()), 'NOT_FOUND')

    async def test_acl_revoked_during_retrieval(self):
        await self.prepare()
        async def revoke(provider, candidates, terms):
            self.assertEqual((await self.set_policy(self.ref, [], 1, 'revoke')).status_code, 200)
            return candidates
        with patch.object(ObjectKnowledgeProvider, 'rank', revoke):
            self.assertEqual(await self.execute(await self.request()), 'NOT_FOUND')

    async def test_wrong_revision_and_forged_authority(self):
        await self.prepare()
        self.args['actor'] = 'operator'
        with self.assertRaisesRegex(RuntimeErrorCode, 'INVALID_TOOL_ARGUMENTS'):
            await self.request()
        del self.args['actor']
        self.args['sources'][0]['source_revision'] += 1
        self.assertEqual(await self.execute(await self.request()), 'KNOWLEDGE_VIEW_CHANGED')

    async def test_fts_no_match(self):
        await self.prepare()
        self.args['query'] = 'absent'
        with patch.object(settings, 'runtime_knowledge_provider', 'sqlite-fts5-v1'):
            self.assertEqual((await self.execute(await self.request()))['items'], [])

    async def test_worker_replay_rechecks_source_access(self):
        await self.prepare()
        channel = WorkerToolChannel(self.gate, self.binding, {'tools': {'lookup': 'search'}}, 0)
        await channel.initialize()
        await channel.bind_session('session')
        call = await channel.handle(dict(method='request', params=dict(tool='lookup', arguments=self.args, key='k')))
        await self.gate.decide(self.run_id, call['id'], call['version'], 'approved', 'fixture')
        advance = dict(method='advance', params=dict(invocation_id=call['id']))
        response = await channel.handle(advance)
        self.assertEqual(response['state'], 'succeeded')
        self.assertIn('共同', response['result']['content'][0]['text'])
        self.assertEqual((await self.set_policy(self.ref, [], 1, 'revoke')).status_code, 200)
        with self.assertRaisesRegex(RuntimeErrorCode, 'NOT_FOUND'):
            await channel.handle(advance)

    async def test_work_revoked_while_reading(self):
        await self.prepare()
        async def revoke(provider, candidates, terms):
            run = await self.console.store.get(self.run_id)
            await self.console.store.revoke(self.run_id, run['version'])
            return candidates
        with patch.object(ObjectKnowledgeProvider, 'rank', revoke):
            result = await self.execute(await self.request())
            self.assertEqual(result, 'AUTH_REVOKED')
