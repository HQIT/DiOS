"""Service admission records a Run without dispatching the request."""

import asyncio
import hashlib
import json
import os
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from sqlalchemy import select

from app.config import settings
from app.models.tables import Agent, ManagedServiceOwner
from app.runtime.database import RuntimeErrorCode
from app.runtime.execution_revisions import compile_profile, load_profile, publish_profile
from app.runtime.package_lock import manifest
from app.runtime.revisions import Revisions
from app.runtime.schema import runs
from app.runtime.store import digest
from app.services import managed_admission
from app.services.managed_service_recovery import CallOwner
from tests import test_managed_runtime as fixtures
from tests.package_admission_fixtures import admit_fixture
from tests.test_adapter_admission import frozen, harness
from tests.test_runtime_capacity import CapacityScenarios
from tests.work_auth_fixtures import policy_fixture


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixtures.ManagedRuntimeTests.asyncSetUp(self)
        self.addAsyncCleanup(fixtures.ManagedRuntimeTests.asyncTearDown, self)
        async with self.sessions() as db:
            (await db.get(Agent, "agent")).mode = "service"
            await db.commit()
        runtime = CapacityScenarios()
        runtime.postgres = bool(os.getenv("DIOS_TEST_POSTGRES_URL"))
        await runtime.asyncSetUp()
        self.addAsyncCleanup(runtime.asyncTearDown)
        self.store, self.db, self.worker = runtime.store, runtime.db, await runtime.worker()
        self.stack.enter_context(patch.object(settings, "runtime_scope", runtime.scope))
        item = manifest(harness(transport="service-http-v1", max_input_bytes=256))
        await admit_fixture(self.db, runtime.scope, self.root, item)
        self.raw = dict(frozen(item), bridge="service-http-v1")
        self.raw.pop("tool_channel")
        self.raw["agent_adapter"]["agent_ref"] = "agent"
        self.raw["launch"].update(kind="service", network="bridge")
        await self.configure()
        self.owner = CallOwner()
        async with self.sessions() as db:
            await self.owner.begin(db, "agent")
        self.addAsyncCleanup(self.owner.close)
        self.request = {"messages": [{"role": "user", "content": "private"}]}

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

    async def configure(self):
        revisions = Revisions(self.db, self.store.scope)
        saved = await revisions.create(uuid4().hex, compile_profile(self.raw), actor="operator")
        self.ref = saved["revision"]["id"]
        _, name, spec, _, _ = await load_profile(self.db, self.store.scope, self.ref)
        self.claim = {"profile_id": name, "profile_digest": spec.fingerprint(), "revision_ref": self.ref}
        self.policy, _ = policy_fixture(self.root, name, spec)
        config = self.policy.configuration()
        config["profiles"][name]["work_scope"] = "project"
        self.policy.path.write_text(json.dumps(config))

    def submit(self, request=None):
        return self.owner.submit(self.store, self.ref, self.policy, self.request if request is None else request)

    async def test_service_disallows_credentials_and_task_only_options(self):
        for option in ({"environment": {"API_KEY": "private"}}, {"mounts": []}, {"network": "host"}):
            with self.subTest(option=option), self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_PROFILE_INVALID"):
                compile_profile({**self.raw, "launch": {**self.raw["launch"], **option}})

    async def test_unstarted_owner_cannot_submit_for_an_active_call(self):
        other = CallOwner()
        other.id = self.owner.id
        with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_CALL_NOT_ACTIVE"):
            await other.submit(self.store, self.ref, self.policy, self.request)
        self.assertIsNone(await self.store.claim(*self.worker, **self.claim))

    async def test_concurrent_retries_store_one_digest_and_no_attempt(self):
        results = await asyncio.gather(*(self.submit() for _ in range(4)))
        async with self.db.read(self.store.scope) as c:
            row = (await c.execute(select(runs).where(runs.c.scope == self.store.scope))).mappings().one()
        self.assertEqual({result["id"] for result in results}, {row["id"]})
        self.assertEqual(row["idempotency_key"], "service:" + self.owner.id)
        self.assertEqual(row["input"]["transport_binding"]["request_digest"], digest(self.request))
        self.assertIsNone(row["attempt_id"])
        self.assertEqual((await self.store.get(row["id"]))["attempts"], [])
        attempt = await self.store.claim(*self.worker, **self.claim)
        self.assertEqual(attempt["run_id"], row["id"])

    async def test_missing_call_owner_cannot_queue_a_run(self):
        async with self.sessions() as db:
            await db.delete(await db.get(ManagedServiceOwner, self.owner.id))
            await db.commit()
        with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_CALL_OWNERSHIP_UNVERIFIED"):
            await self.submit()
        self.assertIsNone(await self.store.claim(*self.worker, **self.claim))

    async def test_call_binds_one_run_without_persisting_chat_or_dispatching(self):
        first = await self.submit()
        self.assertEqual(first["id"], (await self.submit())["id"])
        self.assertEqual(first["input"]["transport_binding"]["call_id"], self.owner.id)
        self.assertNotIn("private", json.dumps(first["input"]))
        for request, code in [(dict(self.request, stream=True), "IDEMPOTENCY_CONFLICT"),
                              ({"text": "中" * 100}, "ADAPTER_INPUT_TOO_LARGE")]:
            with self.subTest(code=code), self.assertRaisesRegex(RuntimeErrorCode, code):
                await self.submit(request)
        self.assertIsNone(await self.store.claim(*self.worker))
        await managed_admission.dispatch(self.owner.id)
        with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_CALL_ALREADY_DISPATCHED"):
            await self.submit()
        self.adapter.start.assert_not_awaited()

    async def test_closed_call_and_changed_policy_or_version(self):
        await self.submit()
        config = self.policy.configuration()
        for key, target in (("subject", config), ("work_scope", config["profiles"][self.raw["id"]])):
            with self.subTest(key=key), patch.dict(target, {key: "other"}):
                self.policy.path.write_text(json.dumps(config))
                with self.assertRaisesRegex(RuntimeErrorCode, "IDEMPOTENCY_CONFLICT"):
                    await self.submit()
        self.raw["launch"]["image"] = "sha256:" + "a" * 64
        await self.configure()
        with self.assertRaisesRegex(RuntimeErrorCode, "IDEMPOTENCY_CONFLICT"):
            await self.submit()
        await self.owner.close()
        with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_CALL_NOT_ACTIVE"):
            await self.submit()
