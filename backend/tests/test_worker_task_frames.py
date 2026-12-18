"""Worker input and JSONL result contract."""

import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock

from app.runtime.bridge import JsonlBridge
from app.runtime.database import RuntimeErrorCode
from dios_sdk import work_input
import test_runtime_worker as workers

SAMPLES = Path(__file__).resolve().parents[2] / "examples/runtime/worker-task"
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
