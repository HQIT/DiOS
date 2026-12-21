import unittest

from app.services.service_runs.protocol import read_run


def turn():
    return {
        "threadId": "conversation",
        "runId": "run",
        "messages": [{"id": "m1", "role": "user", "content": "查询 SP-193"}],
        "tools": [],
        "context": [],
        "state": {},
        "forwardedProps": {},
    }


class ProtocolTests(unittest.TestCase):
    def test_preserves_one_history_in_order(self):
        body = turn()
        body["messages"].insert(0, {"id": "m0", "role": "assistant", "content": "物料编号？"})
        self.assertEqual([m.id for m in read_run(body).messages], ["m0", "m1"])

    def test_input_cannot_choose_credentials_model_or_tools(self):
        for override in [
            {"model": "other"},
            {"api_key": "secret"},
            {"forwardedProps": {"model": "other"}},
            {"tool_selection": {"tool_ids": ["shell"]}},
            {"tools": [{"name": "shell", "description": "", "parameters": {}}]},
            {"state": {"image": "other"}},
            {"session_id": "other"},
        ]:
            with self.subTest(override=override), self.assertRaises(ValueError):
                read_run({**turn(), **override})

    def test_reject_ambiguous_history(self):
        message = turn()["messages"][0]
        for messages in [
            [],
            [message, message],
            [dict(message, content=" ")],
            [dict(message, role="assistant")],
            [dict(message, role="system"), message],
            [dict(message, tool_calls=[])],
        ]:
            with self.subTest(messages=messages), self.assertRaises(ValueError):
                read_run({**turn(), "messages": messages})
