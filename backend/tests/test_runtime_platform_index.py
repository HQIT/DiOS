"""Optional SDK integration: actual E2AG, SQLite, artifact receipts and publication."""
from dataclasses import replace
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from importlib.util import find_spec

import test_runtime_knowledge as fixtures
from app.config import settings
from app.runtime.authorization import WorkAuthorizationContext
from app.runtime.store import digest
from app.runtime.tool_catalog import FileToolCatalog
from app.runtime.tool_invocations import ToolInvocations
from app.services import knowledge_tool
from app.services.knowledge_platform import PlatformProvider
from app.services.knowledge_tool import INDEXED_SCHEMA, RUN_SCOPE_SCHEMA
from app.runtime.worker_tool_channel import WorkerToolChannel
from app.runtime.database import RuntimeErrorCode


@unittest.skipUnless(find_spec("knowledge_platform"), "Install hqit-knowledge-platform for offline integration")
class PlatformTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.KnowledgeTests.asyncSetUp
    asyncTearDown = fixtures.KnowledgeTests.asyncTearDown
    save = fixtures.KnowledgeTests.save
    headers_for = fixtures.KnowledgeTests.headers_for
    publish = fixtures.KnowledgeTests.publish
    set_policy = fixtures.KnowledgeTests.set_policy
    path = fixtures.KnowledgeTests.path
    change = fixtures.KnowledgeTests.change
    url = '/api/os/runtime/knowledge/'

    async def configure(self, publish=True, schema=INDEXED_SCHEMA):
        self.enterContext(patch.multiple(settings, runtime_profiles_dir=str(self.profiles),
            runtime_knowledge_index_profile='review', runtime_knowledge_index_dir=str(self.root),
            runtime_knowledge_provider='knowledge-platform-v1'))
        self.input_catalog.write_text(json.dumps(dict(version=1, inputs=[], dynamic_inputs=True,
                                                      schema={'type':'object'}, requires_e2ag=True)))
        tools, grants = {}, []
        for name, action, schema in [('build_index','knowledge.index.build',{'type':'object'}),
                                     ('search_scoped','knowledge.search',schema)]:
            spec = dict(transport='knowledge-local', name=name, input_schema=schema,
                        approval_required=False, result_schema={'type':'object','required':['content']})
            grant = dict(action=action, resource_kind='mcp_tool', resource_id=name,
                         resource_version=digest(spec), constraint_revision='test-policy')
            grants.append(grant)
            if name == 'build_index' and publish:
                grants.append(dict(grant, action='knowledge.index.publish'))
            tools[name] = dict(spec, enabled=True, permission=grant)
        policy = json.loads(self.policy.path.read_text())
        for layer in policy['profiles']['review']['permissions'].values():
            layer.extend(grants)
        self.policy.path.write_text(json.dumps(policy))
        self.directory['principals']['a']['profiles']['review']['permissions'].extend(grants)
        self.save()
        catalog = self.root/'tools.json'
        catalog.write_text(json.dumps(dict(version=1, tools=tools)))
        self.gate = ToolInvocations(self.console.store, self.policy, FileToolCatalog(catalog), self.console.provider, None)
        self.console.tools = self.gate
        await self.console.store.register_worker('worker', 'instance', 'host', 123, slots=2)

    async def claim(self, run_id):
        store = self.console.store
        a = await store.claim('worker','instance')
        self.args = run_id, a['id'], 'worker','instance', a['epoch']
        data = (await store.get(run_id))['input']
        session = 'session-' + a['id']
        self.call_args = run_id, a['id'], session
        ctx = WorkAuthorizationContext('one', *self.args, a['authorization_epoch'], None,
                                       data['work_authorization_ref'])
        await self.verifier(ctx, 'execute')
        await store.report(*self.args, 1, 'preparing')
        await store.report(*self.args, 2, 'creating_session')
        await self.verifier(replace(ctx, session_id=session), 'execute')
        await store.report(*self.args, 3, 'waiting_model', session_id=session)

    async def invoke(self, name, args, key):
        channel = WorkerToolChannel(self.gate, self.args, {'tools': {name: name}}, 0)
        await channel.initialize()
        await channel.bind_session(self.call_args[2])
        call = await channel.handle(dict(method='request', params=dict(tool=name, arguments=args, key=key)))
        response = await channel.handle(dict(method='advance', params=dict(invocation_id=call['id'])))
        self.assertEqual(response['state'], 'succeeded', response['reason'])
        return json.loads(response['result']['content'][0]['text'])

    async def test_missing_publish_permission_keeps_candidate_inactive(self):
        with self.assertRaises(RuntimeErrorCode):
            await self.build(publish=False)
        current = await self.client.post(self.url+'index-target', headers=self.auth, json=self.ref)
        self.assertIsNone(current.json()['active_generation_id'])
        status = await self.client.get(self.url+'index-jobs/'+self.args[0], headers=self.auth)
        self.assertNotIn('receipt', status.json())

    async def build(self, publish=True, schema=INDEXED_SCHEMA):
        await self.configure(publish, schema)
        self.ref = await fixtures.KnowledgeTests.seeded(self)
        self.auth = self.headers_for('a')
        r = await self.client.post(self.url+'index-target', headers=self.auth, json=self.ref)
        self.assertEqual(r.status_code, 200, r.text)
        target = r.json()['target']
        r = await self.client.post(self.url+'index-jobs', headers=self.auth,
                                   json=dict(target=target,idempotency_key='build'))
        self.assertEqual(r.status_code, 200, r.text)
        await self.claim(r.json()['run_id'])
        return await self.invoke('build_index', dict(target=target), 'build')

    async def test_published_generation_does_not_require_index_submission(self):
        response = await self.build()
        ref = dict(source_id='source', source_revision=1, object_ref=self.ref, **response)
        owner = (await self.console.store.get(self.args[0]))['input']['principal']
        grant = self.directory['principals']['a']['profiles']['review']
        grant.update(actions=['run.read'], permissions=[])
        self.save()
        provider = PlatformProvider(self.console.for_principal(owner))
        target = await provider.pinned(ref)
        self.assertEqual(target['object_ref'], self.ref)
        denied = await self.client.post(self.url+'index-jobs', headers=self.auth,
            json=dict(target=target, idempotency_key='reader'))
        self.assertNotEqual(denied.status_code, 200)
        self.assertEqual(denied.json()['detail'], 'KNOWLEDGE_INDEX_UNAVAILABLE')
        grant['actions'] = []
        self.save()
        with self.assertRaisesRegex(RuntimeErrorCode, 'KNOWLEDGE_INDEX_UNAVAILABLE'):
            await provider.pinned(ref)

    async def test_build_and_scoped_read(self):
        response = await self.build()
        status = await self.client.get(self.url+'index-jobs/'+self.args[0], headers=self.auth)
        self.assertEqual(status.json()['state'], 'published', status.text)
        self.assertEqual(response['generation_id'], status.json()['receipt']['generation_id'])
        target = dict(source_id='source', source_revision=1, object_ref=self.ref, **response)
        args = dict(query='共同',read_mode='indexed',source_limit=1,passages_per_source=2,sources=[target])
        stale = dict(target, generation_id='other')
        # The build run has object access but no search scope.
        unbound = await self.gate.request(*self.call_args, 'search_scoped', args, 'unbound')
        denied = await self.gate.dispatch(self.args[0], unbound['id'], unbound['version'])
        self.assertEqual(denied['state'], 'failed')
        response = await self.client.post('/api/os/runtime/runs', headers=self.auth, json=dict(
            profile_id='review', goal='search', idempotency_key='lookup',
            input_payload=dict(id='lookup', name='lookup', knowledge_sources=[target, stale])))
        self.assertEqual(response.status_code, 202, response.text)
        await self.claim(response.json()['id'])
        result = await self.invoke('search_scoped', args, 'query')
        self.assertEqual(result['items'][0]['passages'][0]['text'], '共同 中文🙂来源')
        outside = dict(args, sources=[dict(target,source_id='outside')])
        attempted = await self.gate.request(*self.call_args, 'search_scoped', outside, 'outside')
        denied = await self.gate.dispatch(self.args[0], attempted['id'], attempted['version'])
        self.assertEqual(denied['state'], 'failed')
        mixed = dict(args, source_limit=2, sources=[target, stale])
        rejected = await self.gate.request(*self.call_args, 'search_scoped', mixed, 'mixed')
        result = await self.gate.dispatch(self.args[0], rejected['id'], rejected['version'])
        self.assertEqual(result['state'], 'failed')
        # The implicit scope includes the stale generation: fail, never skip it.
        implicit = dict(query='共同', read_mode='indexed', passages_per_source=2)
        rejected = await self.gate.request(*self.call_args, 'search_scoped', implicit, 'implicit')
        result = await self.gate.dispatch(self.args[0], rejected['id'], rejected['version'])
        self.assertEqual(result['state'], 'failed')
        await self.set_policy(self.ref, [], 1, 'revoke')
        call = await self.gate.request(*self.call_args, 'search_scoped', args, 'again')
        denied = await self.gate.dispatch(self.args[0], call['id'], call['version'])
        self.assertEqual(denied['state'], 'failed')

    async def test_implicit_run_scope(self):
        # The model gateway requires explicit types even for fixed values.
        self.assertTrue(all('type' in field for field in RUN_SCOPE_SCHEMA['properties'].values()))
        response = await self.build(schema=RUN_SCOPE_SCHEMA)
        target = dict(source_id='source', source_revision=1, object_ref=self.ref, **response)
        response = await self.client.post('/api/os/runtime/runs', headers=self.auth, json=dict(
            profile_id='review', goal='search', idempotency_key='lookup',
            input_payload=dict(id='lookup', name='lookup', knowledge_sources=[target])))
        self.assertEqual(response.status_code, 202, response.text)
        await self.claim(response.json()['id'])
        args = dict(query='共同', read_mode='indexed', passages_per_source=2)
        result = await self.invoke('search_scoped', args, 'query')
        self.assertEqual(result['items'][0]['generation_id'], target['generation_id'])
        self.assertEqual(result['items'][0]['passages'][0]['text'], '共同 中文🙂来源')
        await self.set_policy(self.ref, [], 1, 'revoke')
        call = await self.gate.request(*self.call_args, 'search_scoped', args, 'again')
        denied = await self.gate.dispatch(self.args[0], call['id'], call['version'])
        self.assertEqual(denied['state'], 'failed')


class IndexedScopeTests(unittest.IsolatedAsyncioTestCase):
    """Scope and budget rules with a stubbed index; no SDK required."""
    def setUp(self):
        self.scope = [dict(source_id=f's{n}', source_revision=1, generation_id='g',
                           object_ref=dict(kind='file', id=f'f{n}', version=1)) for n in range(9)]
        self.args = dict(query='共同', read_mode='indexed', passages_per_source=2)
        self.pins, self.fail_at, self.hits, self.text = [], None, 1, '共同'

        async def pinned(ref):
            self.pins.append(ref)
            if len(self.pins) == self.fail_at:
                raise RuntimeErrorCode('KNOWLEDGE_VIEW_CHANGED')
            return ref

        async def candidate(target, sha, **kwargs):
            return dict(passages=[dict(rank=n + 1, text=self.text) for n in range(self.hits)])

        async def authorize(run_id, action):
            self.assertEqual((run_id, action), ('run', 'run.read'))
            return dict(input=dict(payload=dict(sample=dict(knowledge_sources=self.scope))))

        provider = object.__new__(PlatformProvider)
        provider.pinned, provider.candidate = pinned, candidate
        provider.source = AsyncMock(return_value=dict(provenance={}))
        provider.reader = SimpleNamespace(get=AsyncMock(return_value=dict(descriptor=dict(digest='sha256:x'))))
        console = Mock()
        console.return_value.for_principal.return_value = SimpleNamespace(authorize=authorize)
        self.enterContext(patch.multiple(knowledge_tool, TaskConsole=console,
                                         knowledge_provider=Mock(return_value=provider)))
        self.gate = Mock(recheck_dispatch=AsyncMock(return_value={}))

    def item(self):
        return dict(id='call', run_id='run', arguments=self.args, permission=dict(action='knowledge.search'))

    async def search(self):
        response = await knowledge_tool.search_dispatched(self.gate, self.item())
        text = response['content'][0]['text']
        return text if response['isError'] else json.loads(text)

    async def test_full_scope_beyond_eight_is_pinned_before_after_and_on_delivery(self):
        result = await self.search()
        self.assertEqual([x['source_id'] for x in result['items']], [x['source_id'] for x in self.scope])
        self.assertEqual(self.pins, self.scope * 2)
        self.assertNotIn('sources', self.args)
        await knowledge_tool.authorize_delivery(self.gate, self.item())
        self.assertEqual(self.pins, self.scope * 3)

    async def test_last_source_change_rejects_whole_result(self):
        for self.fail_at in (9, 18):
            self.pins.clear()
            self.assertEqual(await self.search(), 'KNOWLEDGE_VIEW_CHANGED')
        self.pins.clear()
        self.fail_at = 9
        with self.assertRaisesRegex(RuntimeErrorCode, 'KNOWLEDGE_VIEW_CHANGED'):
            await knowledge_tool.authorize_delivery(self.gate, self.item())

    async def test_library_pin_denies_unconfigured_or_other_principal(self):
        import os
        import tempfile
        from app.services.published_library import published
        provider = SimpleNamespace(scope="scope", console=SimpleNamespace(
            principal=dict(id="other", issuer="issuer")), reader=AsyncMock())
        with tempfile.NamedTemporaryFile(mode="w") as f:
            json.dump(dict(scope="scope", principal="employee", issuer="issuer"), f)
            f.flush()
            for path in ("", f.name):
                with patch.dict(os.environ, DIOS_LIBRARY_READER=path):
                    with self.assertRaises(RuntimeErrorCode):
                        await published(provider, self.scope[0])
            provider.reader.get.assert_not_awaited()

    async def test_explicit_subset(self):
        self.args.update(sources=self.scope[-1:], source_limit=1)
        self.assertEqual([x['source_id'] for x in (await self.search())['items']], ['s8'])
        self.assertEqual(self.pins, self.scope[-1:] * 2)
        self.args['sources'] = [dict(self.scope[0], generation_id='other')]
        self.assertEqual(await self.search(), 'KNOWLEDGE_SCOPE_DENIED')

    async def test_invalid_arguments(self):
        for extra in (dict(sources=self.scope[:1]), dict(source_limit=1),
                      dict(sources=self.scope[:1], source_limit=2), dict(sources=self.scope, source_limit=9),
                      dict(sources=[], source_limit=0), dict(run_id='other'), dict(knowledge_sources=self.scope),
                      dict(read_mode='direct'), dict(query=' '), dict(passages_per_source=21)):
            with self.subTest(extra=extra), patch.object(self, 'args', dict(self.args, **extra)):
                self.assertEqual(await self.search(), 'INVALID_KNOWLEDGE_QUERY')
        self.assertEqual(self.pins, [])

    async def test_invalid_task_scope(self):
        ref = self.scope[0]
        for self.scope in (None, [], [ref, ref], [dict(ref, extra=1)], [dict(source_id='s0')]):
            with self.subTest(scope=self.scope):
                self.assertEqual(await self.search(), 'KNOWLEDGE_SCOPE_DENIED')
        self.assertEqual(self.pins, [])

    async def test_total_budgets_fail_without_truncation(self):
        self.args['passages_per_source'] = self.hits = 20
        self.assertEqual(await self.search(), 'TOOL_RESULT_TOO_LARGE')
        last = self.scope.pop()
        self.assertEqual(sum(len(x['passages']) for x in (await self.search())['items']), 160)
        self.scope.append(last)
        self.hits, self.text = 1, 'x' * 150000
        self.assertEqual(await self.search(), 'TOOL_RESULT_TOO_LARGE')
