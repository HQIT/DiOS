"""Standalone HTTP contract checks for the fixed AG-UI example."""

import asyncio
import json
import unittest

from ag_ui.core import Event
from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from starlette.requests import ClientDisconnect

from service_sample import ROOT, create


class ServiceExamples(unittest.TestCase):
    def setUp(self):
        self.request = json.loads((ROOT / "service.json").read_bytes())

    def stream(self, *, failure=False):
        with TestClient(create(failure=failure)) as client:
            response = client.post("/v1/runs", json=self.request, headers={"Accept": "text/event-stream"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"].split(";")[0], "text/event-stream")
        self.assertTrue(response.text.endswith("\n\n"))
        adapter = TypeAdapter(Event)
        events = []
        for frame in response.text[:-2].split("\n\n"):
            self.assertTrue(frame.startswith("data: "))
            events.append(adapter.validate_json(frame[6:]))
        return events

    def test_health(self):
        with TestClient(create()) as client:
            self.assertEqual(client.get("/health").status_code, 200)

    def test_stream(self):
        events = self.stream()
        self.assertEqual([e.type for e in events], [
            "RUN_STARTED", "TEXT_MESSAGE_START", "TEXT_MESSAGE_CONTENT",
            "TEXT_MESSAGE_CONTENT", "TEXT_MESSAGE_END", "RUN_FINISHED"])
        for boundary in (events[0], events[-1]):
            self.assertEqual((boundary.thread_id, boundary.run_id),
                             (self.request["threadId"], self.request["runId"]))
        self.assertEqual(len({e.message_id for e in events[1:-1]}), 1)
        self.assertEqual("".join(e.delta for e in events[2:-2]), "sample-1: OK")

    def test_bad_request_never_opens_stream(self):
        missing = self.request.copy()
        del missing["runId"]
        with TestClient(create()) as client:
            for request in (missing, dict(self.request, forwardedProps={"model": "other"})):
                response = client.post("/v1/runs", json=request)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"error": "invalid_request"})

    def test_disconnect_before_completion(self):
        sent = []

        async def send(message):
            if message["type"] == "http.response.body":
                sent.append(message["body"])
                if b"TEXT_MESSAGE_CONTENT" in message["body"]:
                    raise BrokenPipeError

        async def receive():
            return {"type": "http.request", "body": json.dumps(self.request).encode()}

        scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "method": "POST",
                 "path": "/v1/runs", "headers": [], "query_string": b""}
        with self.assertRaises(ClientDisconnect):
            asyncio.run(create()(scope, receive, send))
        self.assertIn(b"TEXT_MESSAGE_CONTENT", sent[-1])
        self.assertNotIn(b"RUN_FINISHED", b"".join(sent))

    def test_error_stream(self):
        events = self.stream(failure=True)
        self.assertEqual([e.type for e in events], ["RUN_STARTED", "RUN_ERROR"])
        self.assertTrue(events[-1].message)


if __name__ == "__main__":
    unittest.main()
