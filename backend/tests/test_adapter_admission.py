"""Contract 0.2 admission uses reviewed harness packages and existing E2AG grants."""

import unittest

import test_runtime_capacity as fixtures
from app.runtime.database import RuntimeErrorCode
from app.runtime.execution_revisions import compile_profile, load_profile
from app.runtime.package_lock import manifest, resolve
from app.runtime.package_payloads import tree_descriptor
from app.runtime.revisions import Revisions
from app.runtime.worker import read_profile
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
        agent_adapter={"package": "agent", "contract_version": "0.2", "requires": ["tool-interception"]},
        tool_channel={"tools": {"lookup": "lookup"}},
    )


class ContractTests(unittest.TestCase):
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
        for change in ({"contract_version": "0.3"}, {"package": "missing"},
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


class SubmissionTests(unittest.IsolatedAsyncioTestCase):
    postgres = False
    asyncSetUp = fixtures.CapacityScenarios.asyncSetUp
    asyncTearDown = fixtures.CapacityScenarios.asyncTearDown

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
