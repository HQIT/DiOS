"""Opt-in Linux integration with a prebuilt DiAgent Headless image and local model responses."""
import asyncio
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.runtime.adapter import LaunchSpec, Mount
from app.runtime.database import RuntimeErrorCode
from app.runtime.docker_adapter import DockerRuntimeAdapter
from app.runtime.work_authorizations import WorkAuthorizationVerifier
from app.runtime.worker import Worker
from app.runtime.worker_tool_channel import POLICY_ENV
import test_runtime_tool_invocations as tools
import test_runtime_worker as workers


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(request)
        first = len(self.server.requests) == 1
        call = dict(index=0, type="function", id="call-1", function=dict(
            name="mcp__dios__lookup", arguments=json.dumps({"query": "sample"})))
        delta = dict(role="assistant", tool_calls=[call]) if first else dict(role="assistant", content="done")
        frame = dict(id="reply", object="chat.completion.chunk", created=1, model="fixture",
                     choices=[dict(index=0, delta=delta, finish_reason="tool_calls" if first else "stop")])
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(("data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n").encode())


@unittest.skipUnless(os.getenv("DIOS_TEST_DOCKER") == "1" and os.getenv("DIOS_TEST_DSH_IMAGE"),
                     "requires local Docker and a managed DSH image")
class HeadlessWorker(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await workers.WorkerTests.asyncSetUp(self)
        self.addAsyncCleanup(workers.WorkerTests.asyncTearDown, self)
        self.adapter = DockerRuntimeAdapter(self.scope)
        self.addCleanup(self.adapter.client.close)
        network = self.adapter.client.networks.create(self.scope, internal=True)
        self.addCleanup(network.remove)
        network.reload()
        ip = network.attrs["IPAM"]["Config"][0]["Gateway"]
        server = ThreadingHTTPServer((ip, 0), Model)
        self.addCleanup(server.server_close)
        self.requests = server.requests = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addAsyncCleanup(asyncio.to_thread, server.shutdown)
        self.addAsyncCleanup(self.cleanup_containers)
        model = dict(provider="openai", model="fixture", base_url=f"http://{ip}:{server.server_port}/v1", api_key="fixture")
        config = self.root / "task.json"
        config.write_text(json.dumps(dict(models=dict(default_model="fixture", models={"fixture": model}),
                                          task=dict(task="placeholder", workspace="/tmp", tool_selection={"tool_ids": []}))))
        control = self.root / "control"
        control.mkdir(mode=0o700)
        self.spec = LaunchSpec(os.environ["DIOS_TEST_DSH_IMAGE"], None, network=network.name,
            working_dir="/app", user=f"{os.getuid()}:{os.getgid()}", memory_bytes=768 * 1024**2, cpu_count=1,
            mounts=(Mount(str(config), "/task.json"), Mount(str(control), "/control", False)),
            environment={"TASK_CONFIG": "/task.json", "DIAGENT_TASK_PROTOCOL_DIR": "/control", "HOME": "/tmp",
                         "NARB_DISABLE_NATIVE_CACHE": "1",  # Load from the image, keeping /tmp noexec.
                         POLICY_ENV: json.dumps({"tools": {"lookup": "search"}})})
        tools.ToolInvocationTests.configure_tools(self)

    async def cleanup_containers(self):
        for c in self.adapter.client.containers.list(all=True, filters={"label": "dios.runtime.scope=" + self.adapter.scope}):
            await asyncio.to_thread(c.remove, force=True)

    async def execute(self, cancel):
        profile = "test-profile"
        digest = self.spec.fingerprint()
        run = await self.store.submit("headless", dict(runtime_profile=profile, profile_digest=digest,
            secret_refs=[], payload={"prompt": "Look up sample"}), authorization=self.policy.admission(profile, digest, []))
        worker = Worker(self.store, self.adapter, profile, self.spec, self.provider, poll_interval=.1,
                        authorization_verifier=WorkAuthorizationVerifier(self.store, self.policy), tool_gate=self.gate)
        async with asyncio.timeout(60), asyncio.TaskGroup() as group:
            task = group.create_task(worker.once())
            while not (items := (await self.gate.list(run["id"]))["items"]):
                if task.done():
                    self.fail(f"Worker ended before approval: {task.result()['state']}")
                await asyncio.sleep(.1)
            item, = items
            self.assertEqual(item["state"], "awaiting_approval")
            self.assertEqual((item["tool_id"], item["arguments"]), ("search", {"query": "sample"}))
            self.assertEqual(self.transport.calls, [])
            self.assertEqual([t["function"]["name"] for t in self.requests[0]["tools"]], ["mcp__dios__lookup"])
            current = await self.store.get(run["id"])
            attempt, = current["attempts"]
            self.assertEqual((item["attempt_id"], item["session_id"]), (attempt["id"], attempt["session_id"]))
            if cancel:
                await self.store.cancel(run["id"], current["version"])
            else:
                await self.gate.decide(run["id"], item["id"], item["version"], "approved", "fixture-approval")
        final = task.result()
        self.assertEqual(final["state"], "cancelled" if cancel else "succeeded")
        ended, = final["attempts"]
        self.assertEqual((ended["id"], ended["session_id"]), (attempt["id"], attempt["session_id"]))
        self.assertEqual(ended["process_instance"], attempt["process_instance"])
        self.assertFalse(ended["remote"]["runtime"]["alive"])
        self.assertEqual(ended["remote"]["runtime"]["exit_code"], 1 if cancel else 0)
        self.assertEqual((await self.adapter.observe(ended["id"])).state, "absent")
        saved, = (await self.gate.list(run["id"]))["items"]
        self.assertEqual(saved["id"], item["id"])
        self.assertEqual(saved["state"], "failed" if cancel else "succeeded")
        self.assertEqual(len(self.transport.calls), 0 if cancel else 1)
        self.assertEqual(len(self.requests), 1 if cancel else 2)
        if cancel:
            self.assertEqual(saved["reason"], "TOOL_NOT_DISPATCHED_RUN_TERMINAL")
            with self.assertRaisesRegex(RuntimeErrorCode, "STALE_OWNER"):
                await self.store.complete(run["id"], ended["id"], worker.worker_id, worker.instance, ended["epoch"],
                                          self.provider, self.provider.put([b"{}"]).key, lambda chunks: True)
        else:
            self.assertIn("中文结果", json.dumps(self.requests[-1]["messages"], ensure_ascii=False))

    async def test_approved(self):
        await self.execute(cancel=False)

    async def test_cancel_while_awaiting_approval(self):
        await self.execute(cancel=True)
