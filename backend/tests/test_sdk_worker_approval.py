"""Image contract examples against the existing Worker, SDK and E2AG test fixtures."""

import asyncio
import os
import socket
import unittest

from app.runtime.worker_tool_channel import WorkerToolChannel
from dios_sdk import ToolChannelClient, WorkloadError
from dios_sdk.mcp import WorkerMcpBridge
import test_runtime_tool_invocations as tools

@unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "Linux peer credentials required")
class GovernedTools(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = f = tools.ToolInvocationTests()
        await f.asyncSetUp()
        self.addAsyncCleanup(f.asyncTearDown)
        self.channel = WorkerToolChannel(f.gate, f.binding, {"tools": {"tool-a": "search"}}, os.getuid())
        self.addAsyncCleanup(self.channel.close)
        await self.channel.open()
        await self.channel.bind_session("session-one")
        self.client = ToolChannelClient(str(self.channel.directory / "channel.sock"))
        await self.client.ready("session-one")
        self.bridge = WorkerMcpBridge(self.client, "example")
        await self.rpc("initialize", {"protocolVersion": "2025-06-18"}, 1)
        await self.rpc("notifications/initialized", {})
        catalog = await self.rpc("tools/list", {}, 2)
        self.assertEqual([t["name"] for t in catalog["tools"]], ["tool-a"])
        self.arguments = {"query": "sample-1"}

    async def rpc(self, method, params, request_id=None):
        frame = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            frame["id"] = request_id
        return await self.bridge.handle(frame)

    async def call(self, decision):
        f = self.fixture
        async with asyncio.timeout(15), asyncio.TaskGroup() as group:
            call = group.create_task(self.rpc("tools/call", {"name": "tool-a", "arguments": self.arguments}, 3))
            while not (items := (await f.gate.list(f.run["id"]))["items"]):
                await asyncio.sleep(.05)
            item, = items
            self.assertEqual(item["state"], "awaiting_approval")
            self.assertEqual(f.transport.calls, [])
            await f.gate.decide(f.run["id"], item["id"], item["version"], decision, "fixture-approval")
        return call.result()

    async def verify(self, arguments):
        return await self.client.request("verify_required", {
            "requirements": [{"tool": "tool-a", "arguments": arguments}]})

    async def test_approved_proof_is_bound_to_arguments(self):
        self.assertFalse((await self.call("approved"))["isError"])
        self.assertEqual(len(self.fixture.transport.calls), 1)
        self.assertTrue((await self.verify(self.arguments))["verified"])
        with self.assertRaisesRegex(WorkloadError, "EVIDENCE_INSUFFICIENT"):
            await self.verify({"query": "other"})

    async def test_denied_call_produces_no_evidence(self):
        result = await self.call("denied")
        self.assertTrue(result["isError"])
        self.assertEqual(result["content"][0]["text"], "TOOL_APPROVAL_DENIED")
        with self.assertRaisesRegex(WorkloadError, "EVIDENCE_INSUFFICIENT"):
            await self.verify(self.arguments)
        self.assertEqual(self.fixture.transport.calls, [])

    async def test_wrong_session_and_unregistered_alias(self):
        with self.assertRaisesRegex(WorkloadError, "SESSION_CHANGED"):
            await self.client.ready("wrong-session")
        reply = await self.rpc("tools/call", {"name": "search", "arguments": self.arguments}, 4)
        self.assertTrue(reply["isError"])
        self.assertEqual((await self.fixture.gate.list(self.fixture.run["id"]))["items"], [])
        self.assertEqual(self.fixture.transport.calls, [])
