"""Worker reuse with real claims, grants, release evidence and process observations."""
import asyncio
from dataclasses import replace
import unittest
from unittest.mock import patch

import test_managed_result as fixtures
from app.runtime.database import RuntimeErrorCode
from app.runtime.lifecycle import Lifecycle
from app.runtime.managed_instance import release_instance
from app.runtime.schema import attempts
from app.runtime.store import runtime_handle


class FencedAdapter(fixtures.LiveAdapter):
    idle = False
    outcome = "released"
    owner = None
    reuses = 0
    launches = 0

    async def start(self, handle, spec):
        self.launches += 1
        self.owner = self.attempt["id"]
        return await super().start(handle, spec)

    async def release(self, handle, session_id, receipt):
        if self.attempt["id"] != self.owner:
            raise RuntimeErrorCode("STALE_OWNER")
        self.idle = True
        return dict(run_id=self.attempt["run_id"], attempt_id=self.owner, session_id=session_id,
                    status=self.outcome, evidence=[receipt])

    async def observe(self, handle):
        obs = await super().observe(handle)
        return replace(obs, state="idle") if self.idle and obs.alive else obs

    async def reuse(self, handle, spec, previous):
        if self.owner != previous["id"] or self.attempt["id"] == self.owner or not self.idle:
            raise RuntimeErrorCode("STALE_OWNER")
        self.owner, self.idle = self.attempt["id"], False
        self.reuses += 1
        return await super().start(handle, spec)


class InstanceTests(unittest.IsolatedAsyncioTestCase):
    postgres = False
    asyncSetUp = fixtures.ManagedResultTests.asyncSetUp
    asyncTearDown = fixtures.ManagedResultTests.asyncTearDown
    setup_worker = fixtures.ManagedResultTests.setup_worker

    async def prepare(self, **policy):
        self.adapter = FencedAdapter()
        self.worker = await self.setup_worker(adapter=self.adapter, instance_policy=policy)
        self.next = await self.store.submit("two", dict(self.profile, payload={"prompt": "next"}),
                                          authorization=self.grant, revision_ref=self.worker.revision_ref)

    async def test_release_excludes_other_worker_and_reuse_binds_new_session(self):
        await self.prepare(mode="resident")
        called, proceed = asyncio.Event(), asyncio.Event()
        original = self.adapter.release

        async def wait(*args):
            called.set()
            await proceed.wait()
            return await original(*args)

        with patch.object(self.adapter, "release", side_effect=wait):
            task = asyncio.create_task(self.worker.once())
            await asyncio.wait_for(called.wait(), 10)
            await self.store.register_worker("other", "other", "other", 1)
            try:
                self.assertIsNone(await self.store.claim("other", "other", profile_id=self.worker.profile_id,
                    profile_digest=self.worker.spec.fingerprint(), revision_ref=self.worker.revision_ref))
            finally:
                proceed.set()
            first = (await task)["attempts"][0]
        second = (await self.worker.once())["attempts"][0]
        self.assertEqual(first["remote"]["disposition"], "ready")
        self.assertEqual(second["remote"]["disposition"], "ready")
        self.assertEqual((self.adapter.launches, self.adapter.reuses), (1, 1))
        self.assertEqual(runtime_handle(first), runtime_handle(second))
        self.assertEqual(first["process_instance"], second["process_instance"])
        self.assertNotEqual(first["session_id"], second["session_id"])
        self.assertNotEqual(first["remote"]["managed_receipt"], second["remote"]["managed_receipt"])
        await release_instance(self.store, self.adapter, first)
        self.assertFalse(self.adapter.stopped)

    async def test_failed_cleanup_keeps_result_and_destroys_instance(self):
        await self.prepare(mode="resident")
        self.adapter.outcome = "quarantined"
        first = await self.worker.once()
        self.assertEqual(first["state"], "succeeded")
        self.assertEqual(first["attempts"][0]["remote"]["disposition"], "removed")
        self.assertTrue(self.adapter.stopped and self.adapter.removed)
        second = await self.worker.once()
        self.assertNotEqual(runtime_handle(first["attempts"][0]), runtime_handle(second["attempts"][0]))
        self.assertEqual(self.adapter.reuses, 0)

    async def test_changed_tool_catalog_retires_instance(self):
        await self.prepare(mode="resident")
        first = (await self.worker.once())["attempts"][0]
        async with self.db.transaction(self.scope) as c:
            launch = dict(first["remote"]["launch"], tool_catalog="prior")
            await c.execute(attempts.update().where(attempts.c.id == first["id"]).values(
                remote=dict(first["remote"], launch=launch)))
        second = (await self.worker.once())["attempts"][0]
        self.assertNotEqual(runtime_handle(first), runtime_handle(second))
        self.assertTrue(self.adapter.removed)
        self.assertEqual(self.adapter.reuses, 0)

    async def test_expired_warm_instance_is_not_reused(self):
        await self.prepare(mode="warm", idle_seconds=60)
        first = (await self.worker.once())["attempts"][0]
        async with self.db.transaction(self.scope) as c:
            await c.execute(attempts.update().where(attempts.c.id == first["id"]).values(
                remote=dict(first["remote"], idle_until=0)))
        second = (await self.worker.once())["attempts"][0]
        self.assertNotEqual(runtime_handle(first), runtime_handle(second))
        self.assertTrue(self.adapter.removed)
        self.assertEqual(self.adapter.reuses, 0)

    async def test_drain_retires_resident_without_restarting(self):
        await self.prepare(mode="resident")
        await self.worker.once()
        await Lifecycle(self.db, self.scope).begin_drain()
        await self.worker.recover()
        self.assertTrue(self.adapter.removed)
        self.assertEqual((await self.worker.once())["state"], "idle")
        self.assertEqual((await self.store.get(self.next["id"]))["attempts"], [])
        self.assertEqual(self.adapter.started, 1)

    async def test_unconfirmed_retirement_retains_occupancy_until_recovery(self):
        await self.prepare(mode="resident")
        self.adapter.outcome = "incomplete"
        with patch.object(self.adapter, "stop", side_effect=TimeoutError):
            first = await self.worker.once()
            self.assertEqual(first["state"], "succeeded")
            self.assertEqual(first["attempts"][0]["remote"]["disposition"], "retiring")
            self.assertEqual((await self.worker.once())["state"], "idle")
        await self.worker.recover()
        self.assertTrue(self.adapter.removed)
        self.assertEqual((await self.worker.once())["state"], "succeeded")

    async def test_revoked_run_cannot_supply_a_ready_instance(self):
        await self.prepare(mode="resident")
        first = await self.worker.once()
        await self.store.revoke(first["id"], first["version"])
        await self.worker.recover()
        self.assertTrue(self.adapter.removed)
        self.assertEqual((await self.worker.once())["state"], "succeeded")
        self.assertEqual(self.adapter.reuses, 0)

    async def test_replaced_process_is_neither_reused_nor_stopped(self):
        await self.prepare(mode="resident")
        first = (await self.worker.once())["attempts"][0]
        observed = await self.adapter.observe(runtime_handle(first))
        with patch.object(self.adapter, "observe", return_value=replace(observed, process_instance="other")):
            second = await self.worker.once()
        self.assertEqual(second["state"], "reconciliation_required")
        self.assertFalse(self.adapter.stopped or self.adapter.removed or self.adapter.reuses)

    async def test_transfer_timeout_keeps_original_launch_without_redispatch(self):
        await self.prepare(mode="resident")
        first = (await self.worker.once())["attempts"][0]
        with patch.object(self.adapter, "reuse", side_effect=TimeoutError):
            second = await self.worker.once()
        self.assertEqual(second["state"], "reconciliation_required")
        remote = second["attempts"][0]["remote"]
        self.assertEqual(remote["previous_attempt_id"], first["id"])
        self.assertEqual(remote["launch"], first["remote"]["launch"])
        self.assertNotIn("managed_receipt", remote)
        self.assertEqual(self.adapter.launches, 1)
        self.assertFalse(self.adapter.stopped or self.adapter.removed)

    async def test_invalid_retention_policy(self):
        with self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER_INSTANCE_POLICY_INVALID"):
            await self.prepare(mode="warm", idle_seconds=True)
