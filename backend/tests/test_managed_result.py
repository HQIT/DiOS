"""Bound adapter snapshots, with the real Worker, grants and artifact store."""
import json
import unittest
from unittest.mock import patch

import test_runtime_capacity as fixtures
from app.runtime.artifacts import LocalArtifacts
from app.runtime.database import RuntimeErrorCode
from app.runtime.execution_revisions import compile_profile, load_profile
from app.runtime.managed_result import confirm_managed_result
from app.runtime.package_lock import manifest
from app.runtime.revisions import Revisions
from app.runtime.store import digest, encoded
from app.runtime.work_authorizations import WorkAuthorizationVerifier
from app.runtime.worker import Worker
from package_admission_fixtures import admit_fixture
from test_adapter_admission import frozen, harness
from test_runtime_worker import FakeAdapter
from work_auth_fixtures import policy_fixture


class LiveAdapter(FakeAdapter):
    def bind_attempt(self, attempt):
        self.attempt = attempt
        return self

    async def start(self, handle, spec):
        run, attempt = (spec.environment[k] for k in ("DIOS_RUN_ID", "DIOS_ATTEMPT_ID"))
        payload = json.loads(spec.environment["DIOS_WORK_INPUT"])
        session, output = "session-" + attempt, digest("task-v2")
        proof = "sha256:" + digest([run, attempt, digest(payload), session, output])
        result = dict(summary="done", evidence=[proof])
        self.snapshot = dict(run_id=run, attempt_id=attempt, session_id=session,
                             status="completed", output_sha256=output, result=result)
        self.data = b"".join(encoded(dict(type=t, session_id=session, **data)) + b"\n"
                             for t, data in [("session", {}), ("result", dict(result=result))])
        return await super().start(handle, spec)

    async def observe(self, handle):
        return self.observation(handle)

    async def get_result(self, handle, session_id):
        return self.snapshot


class ManagedResultTests(unittest.IsolatedAsyncioTestCase):
    postgres = False
    asyncSetUp = fixtures.CapacityScenarios.asyncSetUp
    asyncTearDown = fixtures.CapacityScenarios.asyncTearDown

    async def setup_worker(self, *, adapter=None, instance_policy=None):
        item = harness(max_input_bytes=64)
        item["declaration"]["capabilities"].append("task-result-v2")
        item = manifest(item)
        await admit_fixture(self.db, self.scope, self.root, item)
        raw = frozen(item)
        raw.pop("tool_channel")
        if instance_policy is not None: raw["instance_policy"] = instance_policy
        raw["agent_adapter"]["requires"].append("task-result-v2")
        saved = await Revisions(self.db, self.scope).create("resident", compile_profile(raw), actor="operator")
        ref = saved["revision"]["id"]
        _, name, spec, _, _ = await load_profile(self.db, self.scope, ref)
        policy, grant = policy_fixture(self.root, name, spec)
        profile = dict(runtime_profile=name, profile_digest=spec.fingerprint(), payload={"prompt": "test"})
        self.grant, self.profile = grant, profile
        self.provider = LocalArtifacts(self.root / "artifacts")
        await self.store.submit("one", profile, authorization=grant, revision_ref=ref)
        return Worker(self.store, adapter or LiveAdapter(), name, spec, self.provider, poll_interval=.01, timeout=3,
                      revision_ref=ref, authorization_verifier=WorkAuthorizationVerifier(self.store, policy))

    async def pending(self):
        worker = await self.setup_worker()
        with patch.object(self.store, "complete", side_effect=ConnectionError), self.assertRaises(ConnectionError):
            await worker.once()
        adapter = worker.adapter
        run = await self.store.get(adapter.snapshot["run_id"])
        self.assertEqual(run["state"], "reconciliation_required")
        return run, run["attempts"][0], adapter, worker.authorization_verifier

    async def test_lost_confirmation_replays_original_artifact_without_new_grant(self):
        worker = await self.setup_worker()
        commit = self.store.complete
        async def lose_reply(*args, **kwargs):
            await commit(*args, **kwargs)
            raise ConnectionError("confirmation lost")
        with patch.object(self.store, "complete", side_effect=lose_reply) as write:
            run = await worker.once()
            self.assertEqual(write.await_count, 1)
        self.assertEqual(run["state"], "succeeded")
        a, adapter = run["attempts"][0], worker.adapter
        self.assertTrue(adapter.stopped and adapter.removed)
        async def replay(snapshot):
            return await confirm_managed_result(self.store, run, a, self.provider, snapshot,
                                                frame=snapshot["result"], verifier=None)
        self.assertEqual(await replay(adapter.snapshot), a["remote"]["managed_artifact_id"])
        self.assertEqual((await self.store.get(run["id"]))["version"], run["version"])
        other = dict(adapter.snapshot["result"], summary="other")
        with self.assertRaisesRegex(RuntimeErrorCode, "RESULT_CONFLICT"):
            await replay(dict(adapter.snapshot, result=other))

    async def test_exit_without_independent_receipt_cannot_confirm(self):
        worker = await self.setup_worker()
        async def incomplete(handle, session_id):
            worker.adapter.running = False
            return {"status": "incomplete"}
        worker.adapter.get_result = incomplete
        run = await worker.once()
        self.assertEqual(run["state"], "reconciliation_required")
        self.assertNotIn("managed_receipt", run["attempts"][0]["remote"])

    async def test_recovery_checks_binding_tools_revocation_and_digest(self):
        run, a, adapter, verifier = await self.pending()
        async def accept(**changes):
            return await confirm_managed_result(self.store, run, a, self.provider,
                dict(adapter.snapshot, **changes), frame=adapter.snapshot["result"], verifier=verifier, recover=True)
        for change in ({"output_sha256":"0"*64}, {"session_id":"wrong"}, {"status":"incomplete"},
                       {"attempt_id":"other"}, {"result":dict(adapter.snapshot["result"], summary="other")}):
            with self.assertRaises(RuntimeErrorCode):
                await accept(**change)
        with patch("app.runtime.tool_invocations.require_settled", side_effect=RuntimeErrorCode("TOOL_RECONCILIATION_REQUIRED")):
            with self.assertRaisesRegex(RuntimeErrorCode, "TOOL_RECONCILIATION_REQUIRED"):
                await accept()
        await self.store.revoke(run["id"], run["version"])
        with self.assertRaises(RuntimeErrorCode):
            await accept()
        self.assertEqual((await self.store.get(run["id"]))["state"], "reconciliation_required")
