"""Optional SDK integration: actual E2AG, SQLite, artifact receipts and publication."""
from dataclasses import replace
import json
import unittest
from unittest.mock import patch
from importlib.util import find_spec

import test_runtime_knowledge as fixtures
from app.config import settings
from app.runtime.authorization import WorkAuthorizationContext
from app.runtime.store import digest
from app.runtime.tool_catalog import FileToolCatalog
from app.runtime.tool_invocations import ToolInvocations
from app.services.knowledge_tool import INDEXED_SCHEMA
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

    async def configure(self, publish=True):
        self.enterContext(patch.multiple(settings, runtime_profiles_dir=str(self.profiles),
            runtime_knowledge_index_profile='review', runtime_knowledge_index_dir=str(self.root),
            runtime_knowledge_provider='knowledge-platform-v1'))
        self.input_catalog.write_text(json.dumps(dict(version=1, inputs=[], dynamic_inputs=True,
                                                      schema={'type':'object'}, requires_e2ag=True)))
        tools, grants = {}, []
        for name, action, schema in [('build_index','knowledge.index.build',{'type':'object'}),
                                     ('search_scoped','knowledge.search',INDEXED_SCHEMA)]:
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

    async def build(self, publish=True):
        await self.configure(publish)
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
        await self.set_policy(self.ref, [], 1, 'revoke')
        call = await self.gate.request(*self.call_args, 'search_scoped', args, 'again')
        denied = await self.gate.dispatch(self.args[0], call['id'], call['version'])
        self.assertEqual(denied['state'], 'failed')
