import unittest
from types import SimpleNamespace
import test_runtime_tool_invocations as fixtures
from app.services.runtime_access import AuthorizedTools
from app.runtime.database import RuntimeErrorCode

class ToolResultReferenceTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.ToolInvocationTests.asyncSetUp
    asyncTearDown=fixtures.ToolInvocationTests.asyncTearDown
    request=fixtures.ToolInvocationTests.request
    approve=fixtures.ToolInvocationTests.approve
    async def test_result_reference_is_stable_and_bound_to_attempt(self):
        pending=await self.request()
        self.assertIsNone((await self.gate.get(self.run['id'],pending['id']))['result_object_ref'])
        item=await self.approve(pending)
        await self.gate.dispatch(self.run['id'],item['id'],item['version'])
        first=await self.gate.get(self.run['id'],item['id']);second=await self.gate.get(self.run['id'],item['id'])
        self.assertEqual(first['result_object_ref'],second['result_object_ref']);self.assertEqual(first['result_object_ref']['kind'],'artifact')
        from sqlalchemy import select
        from app.runtime.schema import artifacts
        async with self.db.read(self.scope) as c:
            row=(await c.execute(select(artifacts).where(artifacts.c.id==first['result_object_ref']['id']))).mappings().one()
            self.assertEqual(row['run_id'],self.run['id']);self.assertEqual(row['attempt_id'],first['attempt_id']);self.assertEqual(row['storage_key'],first['result_key'])
    async def test_public_reference_requires_artifact_access(self):
        item=await self.approve(await self.request());await self.gate.dispatch(self.run['id'],item['id'],item['version'])
        async def authorize(*args):pass
        async def denied(*args):raise RuntimeErrorCode('NOT_FOUND')
        console=SimpleNamespace(tools=self.gate,authorize=authorize,artifact=denied)
        self.assertIsNone((await AuthorizedTools(console).get(self.run['id'],item['id']))['result_object_ref'])
        async def allowed(*args):return {}
        console.artifact=allowed
        self.assertIsNotNone((await AuthorizedTools(console).get(self.run['id'],item['id']))['result_object_ref'])