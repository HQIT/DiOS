import json
import unittest

from app.services.service_runs.deepagents import DeepAgentsTurn
from app.services.service_runs.protocol import ServiceConfig, ServiceTurn
from tests.test_service_protocol import turn


def chunk(content=None, reason=None, **delta):
    return json.dumps(
        {"choices": [{"delta": {"content": content, **delta}, "finish_reason": reason}]}
    )


def tool(kind, key="call1", **fields):
    return json.dumps(
        {"type": "tool_call_" + kind, "tool_name": "lookup", "tool_call_id": key, **fields}
    )


class DeepAgentsTests(unittest.TestCase):
    def setUp(self):
        self.run: ServiceTurn = DeepAgentsTurn(turn(), ServiceConfig("qwen", ("lookup",)))

    def test_native_request(self):
        self.assertEqual(self.run.path, "/v1/chat/completions")
        self.assertEqual(
            self.run.request(),
            {
                "model": "qwen",
                "messages": [{"role": "user", "content": "查询 SP-193"}],
                "stream": True,
                "tool_selection": {"tool_ids": ["lookup"]},
            },
        )
        plain = DeepAgentsTurn(turn(), ServiceConfig("local"))
        self.assertEqual(plain.request()["tool_selection"]["tool_ids"], [])

    def test_lookup_and_text(self):
        events = self.run.start()
        self.assertEqual(self.run.start(), [])
        events += self.run.feed("", chunk(role="assistant"))
        events += self.run.feed("", chunk(reasoning_content="internal"))
        events += self.run.feed("tool_call", tool("start", arguments={"id": "SP-193"}))
        events += self.run.feed("tool_call", tool("end", result="24"))
        events += self.run.feed("", chunk("每箱"))
        events += self.run.feed("", chunk("24件"))
        events += self.run.feed("", chunk(reason="stop"))
        events += self.run.feed("", "[DONE]")
        self.assertEqual(
            [e.type for e in events],
            [
                "RUN_STARTED",
                "TOOL_CALL_START",
                "TOOL_CALL_ARGS",
                "TOOL_CALL_END",
                "TOOL_CALL_RESULT",
                "TEXT_MESSAGE_START",
                "TEXT_MESSAGE_CONTENT",
                "TEXT_MESSAGE_CONTENT",
                "TEXT_MESSAGE_END",
                "RUN_FINISHED",
            ],
        )
        self.assertEqual(events[4].tool_call_id, events[1].tool_call_id)
        self.assertEqual(json.loads(events[2].delta), {"id": "SP-193"})
        self.assertEqual(events[5].message_id, events[8].message_id)
        self.assertEqual(events[0].run_id, events[-1].run_id)
        self.assertEqual(self.run.feed("", "[DONE]") + self.run.finish(), [])

    def test_parallel_tools_do_not_cross_runs(self):
        other = DeepAgentsTurn(turn(), ServiceConfig("other"))
        for key in ("a", "b"):
            self.run.feed("tool_call", tool("start", key, arguments={}))
        for key in ("b", "a"):
            (result,) = self.run.feed("tool_call", tool("end", key, result=key))
            self.assertEqual(result.tool_call_id, result.content)
        self.assertEqual(other.feed("tool_call", tool("start", arguments={}))[-1].type, "RUN_ERROR")

    def test_partial_or_invalid_response_never_succeeds(self):
        for data in [
            "[DONE]",
            "bad",
            '{"error":"private"}',
            chunk(reason="length"),
            chunk(reason="stop"),
        ]:
            run = DeepAgentsTurn(turn(), ServiceConfig("model"))
            run.feed("", chunk("partial"))
            events = run.feed("", data) + run.finish()
            self.assertEqual(events[-1].type, "RUN_ERROR")
            self.assertNotIn("private", events[-1].message)
            self.assertEqual(run.feed("", "[DONE]"), [])

    def test_empty_answer(self):
        self.run.feed("", chunk(" ", reason="stop"))
        self.assertEqual(self.run.feed("", "[DONE]")[-1].code, "EMPTY_RESPONSE")

    def test_tool_failure_or_approval_does_not_leak_raw_payload(self):
        for data in [tool("error", error="secret"), tool("end", result="pending_hil token=secret")]:
            run = DeepAgentsTurn(turn(), ServiceConfig("model", ("lookup",)))
            run.feed("tool_call", tool("start", arguments={}))
            (error,) = run.feed("tool_call", data)
            self.assertEqual(error.type, "RUN_ERROR")
            self.assertNotIn("secret", error.model_dump_json())
            self.assertEqual(
                error.code, "SERVICE_TOOL_ERROR" if "error" in data else "APPROVAL_REQUIRED"
            )

    def test_plain_text_with_no_tools_and_repeated_completion(self):
        run = DeepAgentsTurn(turn(), ServiceConfig("plain"))
        events = run.start() + run.feed("message", chunk("hello", reason="stop"))
        events += run.feed("message", "[DONE]") + run.finish()
        self.assertEqual(
            [e.type for e in events],
            [
                "RUN_STARTED",
                "TEXT_MESSAGE_START",
                "TEXT_MESSAGE_CONTENT",
                "TEXT_MESSAGE_END",
                "RUN_FINISHED",
            ],
        )

    def test_unfinished_or_duplicate_tool_cannot_complete(self):
        self.run.feed("", chunk("checking"))
        self.run.feed("tool_call", tool("start", arguments={}))
        self.run.feed("", chunk(reason="stop"))
        self.assertEqual(self.run.feed("", "[DONE]")[-1].type, "RUN_ERROR")
        run = DeepAgentsTurn(turn(), ServiceConfig("plain", ("lookup",)))
        run.feed("tool_call", tool("start", arguments={}))
        self.assertEqual(run.feed("tool_call", tool("start", arguments={}))[-1].type, "RUN_ERROR")
