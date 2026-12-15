"""Image contract examples against the existing Worker, SDK and E2AG test fixtures."""

import asyncio
import json
import os
from pathlib import Path
import socket
import unittest
from unittest.mock import AsyncMock

from app.runtime.bridge import JsonlBridge
from app.runtime.database import RuntimeErrorCode
from app.runtime.worker_tool_channel import WorkerToolChannel
from dios_sdk import ToolChannelClient, WorkloadError, work_input
from dios_sdk.mcp import WorkerMcpBridge
import test_runtime_tool_invocations as tools
import test_runtime_worker as workers

SAMPLES = Path(__file__).resolve().parents[2] / "examples/runtime/dual-mode"
STREAM = (SAMPLES / "task.jsonl").read_bytes()


class TaskContract(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = workers.WorkerTests.asyncSetUp
    asyncTearDown = workers.WorkerTests.asyncTearDown
    submit = workers.WorkerTests.submit
    worker = workers.WorkerTests.worker

    async def test_registered_payload_and_result(self):
        payload = json.loads((SAMPLES / "task.json").read_bytes())
        run = await self.submit(**payload)
        adapter = workers.FakeAdapter(STREAM)
        adapter.start = AsyncMock(wraps=adapter.start)
        result = await self.worker(adapter).once()
        environment = adapter.start.await_args.args[1].environment
        self.assertEqual(work_input(environment), payload)
        self.assertEqual(environment["DIOS_RUN_ID"], run["id"])
        self.assertEqual(environment["DIOS_ATTEMPT_ID"], result["attempts"][0]["id"])
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["attempts"][0]["session_id"], "session-one")

    async def test_nonzero_exit(self):
        await self.submit(**json.loads((SAMPLES / "task.json").read_bytes()))
        result = await self.worker(workers.FakeAdapter(STREAM, exit_code=7)).once()
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["attempts"][0]["error"]["code"], "PROCESS_EXITED")


class TaskFrames(unittest.TestCase):
    def test_incomplete_or_conflicting_output(self):
        session, output, usage, result = STREAM.splitlines(keepends=True)
        for data, code in [
            (output + session + result, "RESULT_FORMAT_INVALID"),
            (session + usage.replace(b"session-one", b"other") + result, "SESSION_CHANGED"),
            (session + result.replace(b"session-one", b"other"), "SESSION_CHANGED"),
            (STREAM.replace(b'["fixture:sample-1"]', b"[]"), "EVIDENCE_INSUFFICIENT"),
            (STREAM[:-1], "RESULT_INCOMPLETE"),
            (STREAM + result, "RESULT_FORMAT_INVALID"),
            (session + b'{"type":"error","code":"AGENT_EXECUTION_REJECTED"}\n', "AGENT_EXECUTION_REJECTED"),
        ]:
            with self.subTest(data=data), self.assertRaisesRegex(RuntimeErrorCode, code):
                JsonlBridge().feed(data, final=True)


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
