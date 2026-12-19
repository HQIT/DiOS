"""Opt-in real Headless integration using the existing task image and isolated fixture model."""
import asyncio
import hashlib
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
from app.runtime.store import digest, runtime_handle
from app.runtime.secret_provider import FileSecretMounts
from test_runtime_tool_invocations import ToolInvocationTests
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

    async def profile(self, tools=False):
        from app.runtime.resident_docker import ResidentDocker
        from app.runtime.resident_tools import ResidentToolDocker
        self.adapter = ResidentToolDocker(self.store) if tools else ResidentDocker(self.store)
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
        if tools:
            item["declaration"]["capabilities"].append("resident-tools-v1")
        item = manifest(item)
        await admit_fixture(self.db, self.scope, self.root, item)
        raw = frozen(item)
        if tools:
            raw.update(id="test-profile",tool_channel={"tools":{"lookup":"search"}},
                       secrets=[dict(ref="gateway", version="v1",target="/run/secrets/gateway")])
            raw["agent_adapter"]["requires"].append("resident-tools-v1")
        else:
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
        return server, ref, name, spec, raw.get("secrets",[])

    async def test_same_scope_then_policy_change(self):
        server, ref, name, spec, _ = await self.profile()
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

    async def test_tools_reauthorize_and_resolve_at_dispatch(self):
        server, ref, name, self.spec, refs = await self.profile(tools=True)
        self.provider = LocalArtifacts(self.root/"artifacts")
        ToolInvocationTests.configure_tools(self)
        self.registration["credential_ref"] = refs[0]
        self.permission["resource_version"] = digest({k:v for k,v in self.registration.items()
                                                       if k not in ("enabled","permission")})
        self.catalog_file.write_text(json.dumps({"version":1,"tools":{"search":self.registration}}))
        config = self.policy.configuration()
        profile = config["profiles"][name]
        profile.update(work_scope="A",secret_refs=refs)
        for permissions in profile["permissions"].values():
            permissions[-1] = self.permission
        self.policy.path.write_text(json.dumps(config))
        catalog = self.root/"secrets.json"
        self.gate.secrets = FileSecretMounts(catalog,self.scope)
        worker = Worker(self.store,self.adapter,name,self.spec,self.provider,poll_interval=.1,timeout=45,
            revision_ref=ref,authorization_verifier=WorkAuthorizationVerifier(self.store,self.policy),
            secret_requests=refs,tool_gate=self.gate)
        attempts = []
        with patch.object(self.transport,"open",wraps=self.transport.open) as opened:
            for turn in range(3):
                server.requests.clear()
                value = dict(runtime_profile=name,profile_digest=self.spec.fingerprint(),
                             secret_refs=refs,payload={"prompt":f"lookup sample {turn}"})
                auth = self.policy.admission(name,self.spec.fingerprint(),refs)
                run = await self.store.submit(f"tools-{turn}",value,authorization=auth,revision_ref=ref)
                async with asyncio.timeout(60), asyncio.TaskGroup() as group:
                    task = group.create_task(worker.once())
                    while not (items := (await self.gate.list(run["id"]))["items"]):
                        if task.done():
                            self.fail(str(task.result()["attempts"][0].get("error")))
                        await asyncio.sleep(.1)
                    item, = items
                    self.assertEqual(item["state"],"awaiting_approval")
                    self.assertEqual(opened.call_count,turn)
                    if turn == 2:
                        current = await self.store.get(run["id"])
                        await self.store.cancel(run["id"],current["version"])
                    else:
                        # Replace the credential after submission and before each approval.
                        secret = self.root/"gateway"
                        token = f"fixture-gateway-{turn}"
                        secret.write_text(token)
                        secret.chmod(0o600)
                        row = dict(state="active",scope=self.scope,profiles=[name],version="v1",
                                   path=str(secret),sha256=hashlib.sha256(token.encode()).hexdigest())
                        catalog.write_text(json.dumps(dict(version=1,secrets={"gateway":row})))
                        catalog.chmod(0o600)
                        await self.gate.decide(run["id"],item["id"],item["version"],"approved","fixture-approval")
                final = task.result()
                a, = final["attempts"]
                attempts.append(a)
                self.assertEqual((item["attempt_id"],item["session_id"]),(a["id"],a["session_id"]))
                self.assertEqual(final["state"],"cancelled" if turn == 2 else "succeeded",a.get("error"))
                if turn < 2:
                    self.assertEqual(opened.call_args.args[1],{"Authorization":"Bearer "+token})
                    self.assertEqual(a["remote"]["disposition"],"ready")
                    container = self.adapter._get(runtime_handle(a))
                    self.assertNotIn("fixture-gateway-",json.dumps([server.requests,container.attrs,final]))
                    mount, = [m for m in container.attrs["Mounts"] if m["Type"]=="bind"]
                    self.assertEqual((mount["Destination"],mount["RW"]),("/run/dios-tools",False))
                    self.assertFalse(os.path.exists(mount["Source"]+"/channel.sock"))
        self.assertEqual(len({a["process_instance"] for a in attempts}),1)
        self.assertEqual(len({a["session_id"] for a in attempts}),3)
        self.assertEqual(len(self.transport.calls),2)
        self.assertEqual((await self.adapter.observe(runtime_handle(attempts[-1]))).state,"absent")
