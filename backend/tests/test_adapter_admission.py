"""Contract 0.2 admission uses reviewed harness packages and existing E2AG grants."""

import asyncio
from dataclasses import replace
import unittest
from unittest.mock import patch

import test_runtime_capacity as fixtures
from app.runtime.adapter import bind_attempt
from app.runtime.authorization import authorize_work
from app.runtime.capacity import queue_status
from app.runtime.database import Database, RuntimeErrorCode
from app.runtime.execution_revisions import compile_profile, load_profile
from app.runtime.package_lock import manifest, resolve
from app.runtime.package_payloads import tree_descriptor
from app.runtime.revisions import Revisions
from app.runtime.store import RuntimeStore
from app.runtime.work_authorizations import WorkAuthorizationVerifier
from app.runtime.worker import Worker, read_profile
from app.runtime.artifacts import LocalArtifacts
from test_runtime_worker import FakeAdapter
from package_admission_fixtures import admit_fixture, declared
from test_execution_revisions import profile
from test_package_lock import package, requirement
from work_auth_fixtures import policy_fixture


def harness(**changes):
    item = declared(package())
    item["declaration"].update(
        adapter=dict(
            contract_version="0.2", id="example", version="1.0", harness="fixture",
            harness_version="1.0", transport="jsonl-v1", max_input_bytes=16,
        ),
        capabilities=["confirmed-cancellation", "isolated-context", "tool-interception"],
    )
    item["declaration"]["adapter"].update(changes)
    return item


def frozen(item):
    lock = resolve([item], [requirement("agent")])
    return dict(
        profile(mode="e2ag"), package_lock=lock, packaged_mounts=[tree_descriptor(lock)],
        agent_adapter={"agent_ref": "a", "package": "agent", "contract_version": "0.2",
                       "requires": ["tool-interception"]},
        tool_channel={"tools": {"lookup": "lookup"}},
    )


class ContractTests(unittest.TestCase):
    def test_resident_tools_require_declared_gateway_only_profile(self):
        item = harness()
        item["declaration"]["capabilities"].extend(["task-result-v2","resident-jsonl-v1","resident-tools-v1"])
        raw = frozen(manifest(item))
        raw["launch"]["command"] = ["--resident"]
        raw["instance_policy"] = {"mode":"resident"}
        raw["agent_adapter"]["requires"].extend(["task-result-v2","resident-jsonl-v1"])
        with self.assertRaisesRegex(RuntimeErrorCode,"ADAPTER_INSTANCE_POLICY_INVALID"):
            compile_profile(raw)
        raw["agent_adapter"]["requires"].append("resident-tools-v1")
        profile = compile_profile(raw)
        self.assertEqual(profile["dependencies"]["adapter"][0]["name"],"resident-docker-tools-v1")
        raw["tool_channel"]["worker_secret_refs"] = ["model"]
        with self.assertRaisesRegex(RuntimeErrorCode,"ADAPTER_INSTANCE_POLICY_INVALID"):
            compile_profile(raw)

    def test_version_transport_limits_and_capability_checks(self):
        for changes in (
            {"contract_version": "0.3"}, {"transport": "task-files"},
            {"max_input_bytes": None}, {"max_input_bytes": True}, {"id": ""},
            {"harness_version": ""}, {"extra": True},
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER"):
                compile_profile(frozen(harness(**changes)))
        item = harness()
        item["declaration"]["capabilities"].append("unknown")
        with self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER_CAPABILITY_UNKNOWN"):
            frozen(item)

    def test_no_tool_grant_still_requires_native_tool_control(self):
        item = harness()
        item["declaration"]["capabilities"].remove("tool-interception")
        raw = frozen(item)
        raw["agent_adapter"]["requires"] = []
        raw.pop("tool_channel")
        with self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER_CAPABILITY_MISSING"):
            compile_profile(raw)

    def test_profile_must_bind_reviewed_root_and_e2ag(self):
        for change in ({"contract_version": "0.3"}, {"package": "missing"}, {"agent_ref": " "},
                       {"requires": ["reattach"]}, {"requires": ["task-events-v1"]}):
            raw = frozen(harness())
            raw["agent_adapter"].update(change)
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER"):
                compile_profile(raw)
        raw = frozen(harness())
        with self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER_BINDING"):
            compile_profile(frozen(declared(package())))
        with self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER"):
            compile_profile(dict(raw, governance={"mode": "trusted-local"}, tool_channel=None))
        raw.pop("agent_adapter")
        with self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER"):
            compile_profile(raw)
        legacy = profile()
        compile_profile(legacy)
        with self.assertRaisesRegex(RuntimeErrorCode, "REVISION_REQUIRED"):
            read_profile("", value=dict(legacy, agent_adapter={}))

    def test_file_adapter_is_valid_metadata_but_cannot_drive_worker_jsonl(self):
        item = harness(transport="task-files", max_input_bytes=None)
        item["declaration"]["capabilities"] = ["task-events-v1", "task-result-v2"]
        raw = frozen(item)
        with self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER_TRANSPORT"):
            compile_profile(raw)

    def test_service_http_adapter_is_valid_metadata_but_cannot_drive_worker(self):
        raw = frozen(harness(transport="service-http-v1"))
        with self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER_TRANSPORT_UNSUPPORTED"):
            compile_profile(raw)
        with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_PROFILE_INVALID"):
            compile_profile(dict(raw, bridge="service-http-v1"))
        with self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER_TRANSPORT_UNSUPPORTED"):
            frozen(harness(transport="service-http-v2"))
        item = harness(transport="service-http-v1")
        item["declaration"]["capabilities"].append("task-events-v1")
        with self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER_CAPABILITY_UNKNOWN"):
            frozen(item)


class SubmissionTests(unittest.IsolatedAsyncioTestCase):
    postgres = False
    asyncSetUp = fixtures.CapacityScenarios.asyncSetUp
    asyncTearDown = fixtures.CapacityScenarios.asyncTearDown
    worker = fixtures.CapacityScenarios.worker

    async def test_agent_occupancy_across_workers_and_revisions(self):
        item = manifest(harness(max_input_bytes=64))
        await admit_fixture(self.db, self.scope, self.root, item)

        async def submit(key, agent, requires):
            raw = frozen(item)
            raw["agent_adapter"].update(agent_ref=agent, requires=requires)
            saved = await Revisions(self.db, self.scope).create(
                key, compile_profile(raw), actor="operator"
            )
            ref = saved["revision"]["id"]
            _, name, spec, _, _ = await load_profile(self.db, self.scope, ref)
            policy, grant = policy_fixture(self.root, name, spec)
            claim = dict(profile_id=name, profile_digest=spec.fingerprint(), revision_ref=ref)
            value = dict(runtime_profile=name, profile_digest=spec.fingerprint(), payload={"agent_ref": key})
            run = await self.store.submit(key, value, authorization=grant, revision_ref=ref)
            return run, claim, policy

        with self.assertRaisesRegex(RuntimeErrorCode, "REVISION_BINDING_SERVER_OWNED"):
            await self.store.submit("spoof", {"agent_ref": "a"})
        first, old, policy = await submit("1", "a", [])
        second, new, _ = await submit("2", "a", ["tool-interception"])
        self.assertNotEqual(old["revision_ref"], new["revision_ref"])
        other_db = Database(self.url)
        self.addAsyncCleanup(other_db.close)
        other = RuntimeStore(other_db, self.scope)
        left, right = await self.worker(), await self.worker(other)
        # A legacy Attempt has no agent_ref and must not block the managed queue.
        await self.store.submit("legacy", {})
        self.assertIsNotNone(await self.store.claim(*left))
        claims = await asyncio.gather(self.store.claim(*left, **old), other.claim(*right, **new))
        self.assertEqual(sum(a is not None for a in claims), 1)
        if claims[0] is None:
            first, second, new, left, right = second, first, old, right, left
        attempt = claims[0] or claims[1]
        binding = (first["id"], attempt["id"], *left, attempt["epoch"])
        await authorize_work(self.store, first, attempt, "execute", session_id="s",
                             verifier=WorkAuthorizationVerifier(self.store, policy))
        with self.assertRaisesRegex(RuntimeErrorCode, "INVALID_REPORT"):
            await self.store.report(*binding, 1, "preparing", remote={"runtime": {"state": "exited"}})
        for seq, phase in enumerate(("preparing", "creating_session", "waiting_model"), 1):
            await self.store.report(*binding, seq, phase, session_id="s")
        self.assertIsNone(await other.claim(*right, **new))
        async with self.db.read(self.scope) as c:
            self.assertEqual((await queue_status(c, self.scope, second))["reason"], "AGENT_BUSY")
        third, different, _ = await submit("3", "b", [])
        self.assertEqual((await other.claim(*right, **different))["run_id"], third["id"])
        current = await self.store.get(first["id"])
        await self.store.cancel(first["id"], current["version"])
        with self.assertRaisesRegex(RuntimeErrorCode, "PROCESS_EXIT_NOT_CONFIRMED"):
            await self.store.confirm_cancel(*binding, "runtime-exit:unobserved")
        self.assertIsNone(await other.claim(*right, **new))
        await self.store.mark_unknown(binding, "RUNTIME_DISAPPEARED")
        self.assertIsNone(await other.claim(*right, **new))
        current = await self.store.get(first["id"])
        await self.store.reconcile_absent(first["id"], current["version"], "confirmed-absent")
        self.assertEqual((await self.store.get(first["id"]))["state"], "cancelled")
        async with self.db.read(self.scope) as c:
            self.assertFalse((await queue_status(c, self.scope, second))["blocked"])
        pending = await other.claim(*right, **new)
        self.assertEqual(pending["run_id"], second["id"])
        await other.reject_unlaunched((second["id"], pending["id"], *right, pending["epoch"]), "PROFILE_CHANGED")
        self.assertEqual((await other.get(second["id"]))["state"], "failed")

    async def supervised_worker(self):
        item = manifest(harness())
        await admit_fixture(self.db, self.scope, self.root, item)
        raw = frozen(item)
        raw.pop("tool_channel")
        refs = []
        for agent in ("a", "b", "changed"):
            raw["agent_adapter"]["agent_ref"] = agent
            if agent == "changed":
                # Same launch digest but different capability requirements.
                raw["agent_adapter"]["requires"] = []
            saved = await Revisions(self.db, self.scope).create(agent, compile_profile(raw), actor="operator")
            refs.append(saved["revision"]["id"])
        _, name, spec, _, _ = await load_profile(self.db, self.scope, refs[0])
        policy, grant = policy_fixture(self.root, name, spec)
        profile = dict(runtime_profile=name, profile_digest=spec.fingerprint(), payload={})
        runs = [await self.store.submit(ref, profile, authorization=grant, revision_ref=ref) for ref in refs]
        adapter = FakeAdapter()
        adapter.bind_attempt = lambda attempt: adapter
        worker = Worker(self.store, adapter, name, spec, LocalArtifacts(self.root / "artifacts"),
                        revision_ref=refs[0], authorization_verifier=WorkAuthorizationVerifier(self.store, policy))
        return worker, refs, runs

    async def test_worker_slots_require_identical_configuration_and_once_claims_one(self):
        worker, refs, runs = await self.supervised_worker()
        for slots, ref in ((0, refs[1]), (3, refs[1]), (2, refs[0]), (2, refs[2])):
            with self.assertRaisesRegex(RuntimeErrorCode, "INVALID_WORKER_LIMIT|WORKER_REVISION_MISMATCH"):
                await worker.serve(once=True, slots=slots, additional_revisions=[ref])
        result = await worker.serve(once=True, slots=2, additional_revisions=[refs[1]])
        self.assertEqual((result["id"], result["state"]), (runs[0]["id"], "succeeded"))
        for run in runs[1:]:
            self.assertEqual((await self.store.get(run["id"]))["attempts"], [])

    async def test_fatal_slot_error_drains_the_other_agent_before_raising(self):
        worker, refs, runs = await self.supervised_worker()
        ready, drained = asyncio.Event(), asyncio.Event()
        start, drain = worker.adapter.start, self.store.drain

        async def launch(handle, spec):
            if spec.environment["DIOS_RUN_ID"] == runs[0]["id"]:
                await ready.wait()
                raise PermissionError("launch denied")
            ready.set()
            await drained.wait()
            return await start(handle, spec)

        async def stop_claiming(worker_id):
            await drain(worker_id)
            drained.set()

        worker.adapter.start, self.store.drain = launch, stop_claiming
        with self.assertRaisesRegex(PermissionError, "launch denied"):
            await asyncio.wait_for(worker.serve(slots=2, additional_revisions=[refs[1]]), 10)
        self.assertEqual((await self.store.get(runs[0]["id"]))["state"], "reconciliation_required")
        self.assertEqual((await self.store.get(runs[1]["id"]))["state"], "succeeded")

    async def test_managed_retry_binds_new_instance_and_recovers_original_exit(self):
        item = manifest(harness())
        await admit_fixture(self.db, self.scope, self.root, item)
        raw = frozen(item)
        raw.pop("tool_channel")
        saved = await Revisions(self.db, self.scope).create("revision", compile_profile(raw), actor="operator")
        ref = saved["revision"]["id"]
        _, name, spec, _, _ = await load_profile(self.db, self.scope, ref)
        policy, grant = policy_fixture(self.root, name, spec)
        profile = dict(runtime_profile=name, profile_digest=spec.fingerprint(), payload={})
        run = await self.store.submit("run", profile, authorization=grant, revision_ref=ref)
        owner = await self.worker()
        first = await self.store.claim(*owner, profile_id=name, profile_digest=spec.fingerprint(), revision_ref=ref)
        binding = (run["id"], first["id"], *owner, first["epoch"])
        verifier = WorkAuthorizationVerifier(self.store, policy)
        await authorize_work(self.store, run, first, "execute", verifier=verifier)
        old = first["remote"]["runtime_instance_id"]
        with self.assertRaisesRegex(RuntimeErrorCode, "INVALID_REPORT"):
            await self.store.report(*binding, 1, "preparing", remote={"runtime_instance_id": "other"})
        with self.assertRaisesRegex(RuntimeErrorCode, "RUNTIME_BINDING_NOT_FOUND"):
            await self.store.report(*binding, 1, "preparing", remote={"launch": {"handle": first["id"]}})
        adapter = FakeAdapter()
        with self.assertRaisesRegex(RuntimeErrorCode, "RUNTIME_CONTROL_UNSUPPORTED"):
            bind_attempt(adapter, first)
        adapter.bind_attempt = lambda attempt: adapter
        async def observe(obs):
            await self.store.observe_process(binding, obs, adapter=adapter.name, boot_id="boot")
        await self.store.report(*binding, 1, "preparing", remote={"launch": {"handle": old, "adapter": adapter.name}})
        with self.assertRaisesRegex(RuntimeErrorCode, "RUNTIME_BINDING_NOT_FOUND"):
            await observe(adapter.observation(first["id"]))
        original = adapter.observation(old)
        await observe(replace(original, state="running", alive=True, pid=123, exit_code=None))
        status = (await self.store.runtime_status())["attempts"][0]
        self.assertEqual((status["runtime_instance_id"], status["attempt_id"]), (old, first["id"]))
        self.assertEqual((status["instance_state"], status["execution_state"]), ("running", "preparing"))
        await observe(replace(original, state="absent", process_instance=None, exit_code=None))
        with self.assertRaisesRegex(RuntimeErrorCode, "PROCESS_CHANGED"):
            await observe(replace(original, process_instance="replacement"))
        await self.store.mark_unknown(binding, "CONTROL_PLANE_UNAVAILABLE")
        await self.store.reconcile_absent(run["id"], (await self.store.get(run["id"]))["version"], "absent")
        await self.store.retry(run["id"], (await self.store.get(run["id"]))["version"])

        worker = Worker(self.store, adapter, name, spec, LocalArtifacts(self.root / "artifacts"),
                        revision_ref=ref, authorization_verifier=verifier)
        with patch.object(self.store, "complete", side_effect=ConnectionError), self.assertRaises(ConnectionError):
            await worker.once()
        current = await self.store.get(run["id"])
        second = next(a for a in current["attempts"] if a["id"] == current["attempt_id"])
        handle = second["remote"]["runtime_instance_id"]
        self.assertNotIn(handle, (old, second["id"]))
        self.assertEqual(second["remote"]["launch"]["handle"], handle)
        receipt = worker.receipts.load(second)
        self.assertEqual(receipt["observation"]["handle"], handle)
        receipt["observation"]["handle"] = old
        with self.assertRaisesRegex(RuntimeErrorCode, "RUNTIME_BINDING_NOT_FOUND"):
            await self.store.resolve_exit(current, second, receipt, worker.artifacts,
                                          session_id=second["session_id"], result_key=None, failure="PROCESS_EXITED")
        self.assertEqual((await worker.recover())[0]["state"], "succeeded")
        self.assertEqual(adapter.started, 1)

    async def test_verified_package_still_requires_authority_and_bounded_input(self):
        item = manifest(harness())
        saved = await Revisions(self.db, self.scope).create(
            "revision", compile_profile(frozen(item)), actor="operator"
        )
        ref = saved["revision"]["id"]
        _, name, spec, _, _ = await load_profile(self.db, self.scope, ref)
        _, grant = policy_fixture(self.root, name, spec)
        value = dict(runtime_profile=name, profile_digest=spec.fingerprint(), payload={})

        async def submit(data, auth=grant):
            return await self.store.submit("test", data, authorization=auth, revision_ref=ref)

        with self.assertRaisesRegex(RuntimeErrorCode, "PACKAGE_NOT_ADMITTED"):
            await submit(value)
        await admit_fixture(self.db, self.scope, self.root, item)
        with self.assertRaisesRegex(RuntimeErrorCode, "WORK_AUTHORIZATION_REQUIRED"):
            await submit(value, None)
        with self.assertRaisesRegex(RuntimeErrorCode, "ADAPTER_INPUT"):
            await submit(dict(value, payload={"x": "汉字测试"}))
        self.assertEqual((await submit(value))["state"], "queued")
