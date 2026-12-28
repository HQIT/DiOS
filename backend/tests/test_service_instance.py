"""Service profiles can be frozen but cannot enter the Task queue."""

import hashlib
import json
import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from app.runtime.database import RuntimeErrorCode
from app.runtime.execution_revisions import compile_profile, load_profile, publish_profile
from app.runtime.package_lock import manifest
from app.runtime.revisions import Revisions
from app.runtime.schema import attempts, runs
from tests.package_admission_fixtures import admit_fixture
from tests.test_adapter_admission import frozen, harness
from tests.test_runtime_capacity import CapacityScenarios
from tests.work_auth_fixtures import policy_fixture


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        runtime = CapacityScenarios()
        runtime.postgres = bool(os.getenv("DIOS_TEST_POSTGRES_URL"))
        await runtime.asyncSetUp()
        self.addAsyncCleanup(runtime.asyncTearDown)
        self.db, self.root, self.store = runtime.db, runtime.root, runtime.store
        item = manifest(harness(transport="service-http-v1", max_input_bytes=256))
        await admit_fixture(self.db, runtime.scope, self.root, item)
        self.raw = dict(frozen(item), bridge="service-http-v1")
        self.raw.pop("tool_channel")
        self.raw["agent_adapter"]["agent_ref"] = "agent"
        self.raw["launch"].update(kind="service", network="agent-private")

    async def test_publish_service_freezes_package_and_image(self):
        raw = dict(self.raw, launch=dict(self.raw["launch"], image="example:latest"))
        raw.pop("packaged_mounts")
        lock = raw.pop("package_lock")
        (self.root / "lock.json").write_text(json.dumps(lock))
        blobs = self.root / "blobs"
        blobs.mkdir()
        (blobs / hashlib.sha256(b"original").hexdigest()).write_bytes(b"original")
        raw["package_source"] = {"lock": "lock.json", "blobs": "blobs"}
        path = self.root / "profile.json"
        path.write_text(json.dumps(dict(raw, package_lock=lock)))
        with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_PROFILE_INVALID"):
            await publish_profile(self.db, self.store.scope, path, uuid4().hex, "operator")
        path.write_text(json.dumps(raw))
        with patch("docker.from_env") as factory:
            images = factory.return_value.images
            images.get.return_value.id = "sha256:" + "a" * 64
            images.get.return_value.attrs = {}
            images.build.return_value = (Mock(id="sha256:" + "b" * 64), [])
            saved = await publish_profile(self.db, self.store.scope, path, uuid4().hex, "operator")
            images.get.assert_any_call("example:latest")
            images.build.assert_called_once()
        loaded, _, spec, _, _ = await load_profile(self.db, self.store.scope, saved["revision"]["id"])
        self.assertEqual(spec.image, "sha256:" + "b" * 64)
        self.assertEqual(loaded["package_lock"], lock)
        self.assertNotIn("package_source", loaded)
        self.assertFalse(spec.mounts)

    async def test_service_cannot_enter_task_queue_even_with_work_scope(self):
        revisions = Revisions(self.db, self.store.scope)
        saved = await revisions.create(uuid4().hex, compile_profile(self.raw), actor="operator")
        self.ref = saved["revision"]["id"]
        _, name, spec, _, refs = await load_profile(self.db, self.store.scope, self.ref)
        self.policy, _ = policy_fixture(self.root, name, spec)
        config = self.policy.configuration()
        config["profiles"][name]["work_scope"] = "project"
        self.policy.path.write_text(json.dumps(config))
        grant = self.policy.admission(name, spec.fingerprint(), refs)
        self.assertEqual(grant["work_scope"], "project")
        value = {"runtime_profile": name, "profile_digest": spec.fingerprint()}
        binding = {"protocol": self.raw["bridge"], "call_id": "call", "request_digest": "a" * 64}
        for attempt in (value, dict(value, transport_binding=binding)):
            with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_CALL_BINDING_REQUIRED"):
                await self.store.submit("service:call", attempt, revision_ref=self.ref, authorization=grant)
        async with self.db.read(self.store.scope) as c:
            pending = runs.select().select_from(runs.outerjoin(attempts))
            self.assertIsNone((await c.execute(pending.where(runs.c.scope == self.store.scope))).first())

    async def test_service_disallows_credentials_and_task_only_options(self):
        for option in ({"environment": {"API_KEY": "private"}}, {"mounts": []}, {"network": "host"},
                       {"command": ["run\x00"]}, {"command": ["run", "a\x00b"]},
                       {"network": "bridge"}, {"network": "none"}, {"network": "container:other"}):
            with self.subTest(option=option), self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_PROFILE_INVALID"):
                compile_profile({**self.raw, "launch": {**self.raw["launch"], **option}})
        with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_PROFILE_INVALID"):
            compile_profile(dict(self.raw, governance={"mode": "e2ag", "token": "private"}))
        with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_PROFILE_INVALID"):
            compile_profile(dict(self.raw, secrets=[{"ref": "model/key", "version": "v1", "target": "/run/secrets/key"}]))
        with self.assertRaisesRegex(RuntimeErrorCode, "PACKAGE_EXECUTION_BINDING_INVALID"):
            compile_profile(dict(self.raw, packaged_mounts=self.raw["packaged_mounts"] + [{"target": "/other"}]))
