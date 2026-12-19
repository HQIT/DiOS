"""Opt-in real Headless integration using the existing task image and isolated fixture model."""
import asyncio
import io
import json
import os
import threading
import unittest
from unittest.mock import patch
from http.server import ThreadingHTTPServer

from app.runtime.artifacts import LocalArtifacts
from app.runtime.database import RuntimeErrorCode
from app.runtime.execution_revisions import compile_profile, load_profile
from app.runtime.package_lock import manifest
from app.runtime.revisions import Revisions
from app.runtime.store import runtime_handle
from app.runtime.work_authorizations import WorkAuthorizationVerifier
from app.runtime.worker import Worker
from package_admission_fixtures import admit_fixture
from test_adapter_admission import frozen, harness
import test_headless_worker as headless
from test_runtime_capacity import CapacityScenarios
from work_auth_fixtures import policy_fixture


@unittest.skipUnless(os.getenv("DIOS_TEST_DOCKER") == "1" and os.getenv("DIOS_TEST_DSH_IMAGE"),
                     "requires resident-capable managed image")
class ResidentDockerTests(unittest.IsolatedAsyncioTestCase):
    postgres = False
    asyncSetUp = CapacityScenarios.asyncSetUp
    asyncTearDown = CapacityScenarios.asyncTearDown

    async def test_same_scope_then_policy_change(self):
        from app.runtime.resident_docker import ResidentDocker
        self.adapter = ResidentDocker(self.store)
        client = self.adapter.client
        self.addCleanup(client.close)
        network = client.networks.create(self.scope, internal=True)
        self.addCleanup(network.remove)
        network.reload()
        ip = network.attrs["IPAM"]["Config"][0]["Gateway"]
        server = ThreadingHTTPServer((ip, 0), headless.Model)
        self.addCleanup(server.server_close)
        server.requests = [None]  # Text-only responses from the existing model fixture.
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addAsyncCleanup(asyncio.to_thread, server.shutdown)
        model = dict(provider="openai", model="fixture", base_url=f"http://{ip}:{server.server_port}/v1")
        config = dict(models=dict(default_model="fixture", models={"fixture":model}),
                      task=dict(task="fixture",workspace="/tmp",tool_selection={"tool_ids":[]}))
        base = client.images.get(os.environ["DIOS_TEST_DSH_IMAGE"]).id
        dockerfile = "FROM " + base + "\nRUN echo '" + json.dumps(config) + "' > /task.json\n"
        image, _ = client.images.build(fileobj=io.BytesIO(dockerfile.encode()), rm=True, pull=False)
        self.addCleanup(client.images.remove, image.id)
        self.addAsyncCleanup(headless.HeadlessWorker.cleanup_containers, self)
        item = harness(max_input_bytes=16384)
        item["declaration"]["capabilities"].extend(["task-result-v2","resident-jsonl-v1"])
        item = manifest(item)
        await admit_fixture(self.db, self.scope, self.root, item)
        raw = frozen(item)
        raw.pop("tool_channel")
        raw["agent_adapter"]["requires"].extend(["task-result-v2","resident-jsonl-v1"])
        raw["instance_policy"] = {"mode":"resident"}
        raw["launch"].update(image=image.id, command=["--resident"], network=network.name,
            working_dir="/app", user=f"{os.getuid()}:{os.getgid()}", memory_bytes=768*1024**2,
            environment={"TASK_CONFIG":"/task.json","DIAGENT_TASK_PROTOCOL_DIR":"/tmp/control",
                         "HOME":"/tmp","NARB_DISABLE_NATIVE_CACHE":"1"})
        saved = await Revisions(self.db,self.scope).create("resident",compile_profile(raw),actor="operator")
        ref = saved["revision"]["id"]
        _, name, spec, _, _ = await load_profile(self.db,self.scope,ref)
        policy, grant = policy_fixture(self.root,name,spec)
        worker = Worker(self.store,self.adapter,name,spec,LocalArtifacts(self.root/"artifacts"),
            poll_interval=.1,timeout=30,revision_ref=ref,authorization_verifier=WorkAuthorizationVerifier(self.store,policy))

        value = dict(runtime_profile=name,profile_digest=spec.fingerprint(),payload={"prompt":"invalid"})
        with self.assertRaisesRegex(RuntimeErrorCode,"RESIDENT_SCOPE_REQUIRED"):
            await self.store.submit("missing",value,authorization=grant,revision_ref=ref)
        with self.assertRaisesRegex(RuntimeErrorCode,"REVISION_BINDING_SERVER_OWNED"):
            await self.store.submit("spoof",dict(value,work_scope_digest="fake"),authorization=grant,revision_ref=ref)

        async def execute(prompt, scope, restart=False):
            config = policy.configuration()
            config["profiles"][name]["work_scope"] = scope
            policy.path.write_text(json.dumps(config))
            auth = policy.admission(name,spec.fingerprint(),[])
            submitted = await self.store.submit(prompt,dict(runtime_profile=name,profile_digest=spec.fingerprint(),
                payload={"prompt":prompt}),authorization=auth,revision_ref=ref)
            if restart:
                with patch.object(self.store,"complete",side_effect=ConnectionError), self.assertRaises(ConnectionError):
                    await worker.once()
                replacement = Worker(self.store,self.adapter,name,spec,worker.artifacts,revision_ref=ref,
                                     authorization_verifier=worker.authorization_verifier)
                self.assertEqual((await replacement.recover())[0]["state"],"succeeded")
                run = await self.store.get(submitted["id"])
            else:
                run = await worker.once()
            a, = run["attempts"]
            self.assertEqual(run["state"],"succeeded",a.get("error"))
            self.assertEqual(a["remote"]["disposition"],"ready")
            return a

        first = await execute("first-marker","A")
        handle = runtime_handle(first)
        second = await execute("second-marker","A",restart=True)
        self.assertEqual(first["process_instance"],second["process_instance"])
        self.assertNotEqual(first["session_id"],second["session_id"])
        self.assertIn("first-marker",json.dumps(server.requests[-1]))
        with self.assertRaisesRegex(RuntimeErrorCode,"STALE_OWNER"):
            await self.adapter.bind_attempt(first).stop(handle)
        third = await execute("third-marker","B")
        self.assertNotEqual(second["process_instance"],third["process_instance"])
        self.assertEqual((await self.adapter.observe(handle)).state,"absent")
        self.assertNotIn("first-marker",json.dumps(server.requests[-1]))
        self.assertNotIn("second-marker",json.dumps(server.requests[-1]))
        self.assertEqual(len(server.requests),4)
        await worker.serve(once=True)
        self.assertEqual((await self.adapter.observe(runtime_handle(third))).state,"absent")
