"""Service admission records a Run without dispatching the request."""

import asyncio
import hashlib
import json
import os
import secrets
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from sqlalchemy import select, text

from app.config import settings
from app.models.tables import Agent, ManagedServiceOwner
from app.runtime.authorization import authorize_work
from app.runtime.database import RuntimeErrorCode
from app.runtime.execution_revisions import compile_profile, load_profile, publish_profile
from app.runtime.package_lock import manifest
from app.runtime.principal_updates import update
from app.runtime.revisions import Revisions
from app.runtime.schema import attempts, runs
from app.runtime.store import digest
from app.runtime.work_auth_schema import work
from app.runtime.work_authorizations import WorkAuthorizationVerifier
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

    def principals(self):
        config = self.policy.configuration()
        name = self.raw["id"]
        permissions = config["profiles"][name]["permissions"]["caller"]
        catalog = self.root / "principals.json"
        config["identity_catalog"] = str(catalog)
        self.policy.path.write_text(json.dumps(config))
        now = time.time()
        tokens = {key: secrets.token_urlsafe(32) for key in ("alice", "bob", "outside")}
        rows = {
            key: dict(subject=key, actor="service", scope=scope, enabled=True, revision=1,
                      expires_at=now + 3600, profiles={name: dict(actions=["run.submit"], permissions=permissions)},
                      tokens=[dict(sha256=hashlib.sha256(tokens[key].encode()).hexdigest(),
                                   enabled=True, not_before=now, expires_at=now + 3600)])
            for key, scope in (("alice", self.store.scope), ("bob", self.store.scope), ("outside", "other"))
        }
        doc = dict(version=1, issuer="fixture", audience="dios-runtime", principals=rows)
        catalog.write_text(json.dumps(doc))
        provider = self.policy.identity_provider()
        return {key: provider.authenticate(token, rows[key]["scope"]) for key, token in tokens.items()}

    def submit_as(self, principal):
        return self.owner.submit(self.store, self.ref, self.policy, self.request, principal=principal)

    async def test_call_requires_a_current_principal_in_the_same_scope(self):
        people = self.principals()
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
            await self.submit_as(people["outside"])
        run = await self.submit_as(people["alice"])
        self.assertEqual(run["id"], (await self.submit_as(people["alice"]))["id"])
        with self.assertRaisesRegex(RuntimeErrorCode, "IDEMPOTENCY_CONFLICT"):
            await self.submit_as(people["bob"])
        receipt = await update(self.store, self.policy.identity_provider().path, "alice", 1, {"enabled": False})
        self.assertEqual(receipt["direct_work_revoked"], 1)
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_PRINCIPAL_REVOKED"):
            await self.submit_as(people["alice"])
        attempt = await self.store.claim(*self.worker, **self.claim)
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_PRINCIPAL_REVOKED"):
            await authorize_work(self.store, run, attempt, "execute",
                                 verifier=WorkAuthorizationVerifier(self.store, self.policy))

    async def queue_registration(self, principal):
        # PostgreSQL revision reads take the same advisory lock. Read the immutable
        # snapshot before the competing write so only the submission is queued.
        if self.db.write_gate is None:
            snapshot = await load_profile(self.db, self.store.scope, self.ref)
            self.enterContext(patch("app.runtime.execution_revisions.load_profile", return_value=snapshot))

        async def enqueue():
            self.pending = asyncio.create_task(self.submit_as(principal))
            async with asyncio.timeout(5):
                if self.db.write_gate:
                    while not self.db.write_gate.snapshot()["queued"]:
                        await asyncio.sleep(0.005)
                else:
                    # Match only this scope's 64-bit transaction lock (Database._transaction).
                    key = hashlib.sha256(self.store.scope.encode()).digest()
                    waiting = text(
                        "SELECT 1 FROM pg_locks WHERE locktype='advisory' AND NOT granted "
                        "AND database=(SELECT oid FROM pg_database WHERE datname=current_database()) "
                        "AND classid=:hi AND objid=:lo AND objsubid=1"
                    )
                    parts = {"hi": int.from_bytes(key[:4], "big"), "lo": int.from_bytes(key[4:8], "big")}
                    async with self.db.engine.connect() as c:
                        while not await c.scalar(waiting, parts):
                            await asyncio.sleep(0.005)
        return enqueue

    async def assert_registration_rejected(self, code):
        with self.assertRaisesRegex(RuntimeErrorCode, code):
            await self.pending
        async with self.db.read(self.store.scope) as c:
            for table in (runs, work):
                self.assertIsNone(await c.scalar(select(table.c.id).where(table.c.scope == self.store.scope)))
            self.assertIsNone(await c.scalar(select(attempts.c.id).where(attempts.c.worker_id == self.worker[0])))
        self.assertIsNone(await self.store.claim(*self.worker, **self.claim))

    async def test_disable_committed_before_queued_registration(self):
        enqueue = await self.queue_registration(self.principals()["alice"])
        receipt = await update(self.store, self.policy.identity_provider().path, "alice", 1,
                               {"enabled": False}, authorize=enqueue)
        self.assertEqual(receipt["direct_work_revoked"], 0)
        await self.assert_registration_rejected("AUTH_PRINCIPAL_REVOKED")

    async def test_revision_changed_while_registration_queued(self):
        enqueue = await self.queue_registration(self.principals()["alice"])
        await update(self.store, self.policy.identity_provider().path, "alice", 1,
                     {"expires_at": time.time() + 1800}, authorize=enqueue)
        await self.assert_registration_rejected("AUTH_PRINCIPAL_REVOKED")

    async def test_policy_changed_while_registration_queued(self):
        enqueue = await self.queue_registration(self.principals()["alice"])
        async with self.db.transaction(self.store.scope):
            await enqueue()
            config = self.policy.configuration()
            config["profiles"][self.raw["id"]]["work_scope"] = "other"
            self.policy.path.write_text(json.dumps(config))
        await self.assert_registration_rejected("WORK_POLICY_CHANGED")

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
