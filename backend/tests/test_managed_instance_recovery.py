"""Worker restart uses the original bound executor without replaying work."""
import asyncio
from dataclasses import replace
import unittest
from unittest.mock import patch

import test_adapter_admission as admission
import test_managed_result as fixtures
from app.runtime.database import RuntimeErrorCode
from app.runtime.execution_revisions import load_profile
from app.runtime.worker import Worker


class ManagedRecoveryTests(unittest.IsolatedAsyncioTestCase):
    postgres = False
    asyncSetUp = fixtures.ManagedResultTests.asyncSetUp
    asyncTearDown = fixtures.ManagedResultTests.asyncTearDown
    setup_worker = fixtures.ManagedResultTests.setup_worker
    pending = fixtures.ManagedResultTests.pending

    async def restart(self):
        run, a, adapter, verifier = await self.pending()
        ref = run["input"]["revision_ref"]
        _, name, spec, _, _ = await load_profile(self.db, self.scope, ref)
        worker = Worker(self.store, adapter, name, spec, self.provider, revision_ref=ref,
                        authorization_verifier=verifier)
        return run, a, adapter, worker

    async def test_restart_observes_then_confirms_same_attempt_once(self):
        run, a, adapter, worker = await self.restart()
        complete = adapter.snapshot
        adapter.snapshot = dict(complete, status="incomplete")
        with patch.object(adapter, "get_result", wraps=adapter.get_result) as query:
            self.assertEqual((await worker.recover())[0]["state"], "reconciliation_required")
            query.assert_awaited_once_with(a["remote"]["runtime_instance_id"], a["session_id"])
        self.assertFalse(adapter.stopped)
        self.assertEqual(adapter.attempt["epoch"], a["epoch"])
        adapter.snapshot = complete
        self.assertEqual((await worker.recover())[0]["state"], "succeeded")
        self.assertEqual(await worker.recover(), [])
        result = await self.store.get(run["id"])
        self.assertEqual([row["id"] for row in result["attempts"]], [a["id"]])
        self.assertTrue(result["attempts"][0]["remote"]["managed_artifact_id"])
        self.assertEqual(adapter.started, 1)
        with self.assertRaisesRegex(RuntimeErrorCode, "STALE_OWNER"):
            await self.store.heartbeat(run["id"], a["id"], a["worker_id"], a["worker_instance"], a["epoch"])

    async def test_disconnected_or_replaced_instance_stays_occupied(self):
        run, a, adapter, worker = await self.restart()
        observed = adapter.observation(a["remote"]["runtime_instance_id"])
        async def unavailable(handle, session_id):
            await asyncio.Event().wait()
        with patch.object(adapter, "get_result", side_effect=unavailable):
            observed_runs = await asyncio.wait_for(worker.recover(), timeout=10)
            self.assertEqual(observed_runs[0]["error"], "OBSERVATION_UNAVAILABLE")
        adapter.snapshot = {"status": "unknown"}
        self.assertEqual((await worker.recover())[0]["state"], "reconciliation_required")
        with patch.object(adapter, "observe", return_value=replace(observed, process_instance="other")), \
                patch.object(adapter, "get_result") as query:
            self.assertEqual((await worker.recover())[0]["error"], "PROCESS_CHANGED")
            query.assert_not_awaited()
        self.assertEqual((await self.store.get(run["id"]))["version"], run["version"])
        self.assertFalse(adapter.stopped)
        self.assertEqual(adapter.started, 1)

    async def test_incomplete_or_conflicting_result_cannot_fall_back_to_exit(self):
        run, a, adapter, worker = await self.restart()
        data = adapter.data
        adapter.data = data.splitlines(keepends=True)[0]
        self.assertEqual((await worker.recover())[0]["error"], "RESULT_INCOMPLETE")
        adapter.data = data.replace(a["session_id"].encode(), b"other")
        self.assertEqual((await worker.recover())[0]["error"], "SESSION_CHANGED")
        adapter.data = data
        worker.output_limit = len(data) - 1
        self.assertEqual((await worker.recover())[0]["error"], "OUTPUT_LIMIT_EXCEEDED")
        worker.output_limit = len(data)
        adapter.snapshot["result"]["summary"] = "changed"
        self.assertEqual((await worker.recover())[0]["error"], "RESULT_CONFLICT")
        adapter.running = False
        self.assertEqual((await worker.recover())[0]["state"], "reconciliation_required")
        self.assertEqual((await self.store.get(run["id"]))["version"], run["version"])

    async def test_cancel_requires_bound_stop_and_original_exit(self):
        run, a, adapter, worker = await self.restart()
        await self.store.cancel(run["id"], run["version"])
        handle = a["remote"]["runtime_instance_id"]
        alive = adapter.observation(handle)
        with patch.object(adapter, "stop", return_value=alive) as stop:
            self.assertEqual((await worker.recover())[0]["state"], "reconciliation_required")
            stop.assert_awaited_once_with(handle)
            stop.return_value = replace(alive, alive=False, state="exited", process_instance="other")
            self.assertEqual((await worker.recover())[0]["error"], "PROCESS_CHANGED")
        self.assertEqual((await worker.recover())[0]["state"], "cancelled")
        self.assertTrue(adapter.stopped)
        self.assertEqual(adapter.started, 1)

    async def test_failed_receipt_checked_before_stop(self):
        run, a, adapter, worker = await self.restart()
        evidence = adapter.snapshot.pop("result")["evidence"]
        adapter.snapshot.update(status="failed", error_code="engine_error", evidence=[])
        self.assertEqual((await worker.recover())[0]["error"], "RESULT_DIGEST_MISMATCH")
        self.assertFalse(adapter.stopped)
        adapter.snapshot["evidence"] = evidence
        adapter.data = adapter.data.splitlines(keepends=True)[0] + b'{"type":"error","code":"AGENT_EXECUTION_REJECTED"}\n'
        self.assertEqual((await worker.recover())[0]["state"], "failed")
        self.assertTrue(adapter.stopped)
        self.assertEqual((await self.store.get(run["id"]))["attempts"][0]["error"]["code"],
                         "AGENT_EXECUTION_REJECTED")

    async def test_on_demand_revocation_still_requires_exit(self):
        worker, _, runs = await admission.SubmissionTests.supervised_worker(self)
        adapter = worker.adapter
        with patch.object(adapter, "observe", side_effect=asyncio.CancelledError), self.assertRaises(asyncio.CancelledError):
            await worker.once()
        run = await self.store.get(runs[0]["id"])
        a = run["attempts"][0]
        await self.store.mark_unknown((run["id"], a["id"], a["worker_id"], a["worker_instance"], a["epoch"]),
                                      "CONTROL_PLANE_UNAVAILABLE")
        with patch.object(adapter, "observe", side_effect=adapter.observation), \
                patch.object(adapter, "get_result", create=True) as query:
            self.assertEqual((await worker.recover())[0]["state"], "reconciliation_required")
            self.assertFalse(adapter.stopped)
            await self.store.revoke(run["id"], (await self.store.get(run["id"]))["version"])
            self.assertEqual((await worker.recover())[0]["state"], "failed")
            query.assert_not_called()
        self.assertTrue(adapter.stopped)
        self.assertEqual((await self.store.get(run["id"]))["attempts"][0]["error"]["code"], "AUTH_REVOKED")
