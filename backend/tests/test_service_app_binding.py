"""Exercise deployment policy, live principal changes and the service target together."""

import hashlib
import json
import secrets
import time
import unittest
from unittest.mock import patch

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.config import settings
from app.models.tables import Agent
from app.runtime.database import RuntimeErrorCode
from app.runtime.principal_updates import projection, update
from app.services.service_app_binding import authorize_application
from test_runtime_oauth_source import SourceFixture
import test_runtime_principals as fixtures


class ServiceBindingTests(unittest.IsolatedAsyncioTestCase):
    save = fixtures.PrincipalTests.save
    headers_for = fixtures.PrincipalTests.headers_for
    asyncTearDown = fixtures.PrincipalTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.PrincipalTests.asyncSetUp(self)
        self.enterContext(patch.object(settings, "runtime_policy_file", str(self.policy.path)))
        self.enterContext(patch.object(settings, "runtime_scope", "one"))
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Agent.__table__.create)
        self.agents = await self.enterAsyncContext(AsyncSession(engine))
        self.agents.add_all([Agent(id=k, name=k) for k in ("first", "second")])
        await self.agents.commit()

        self.config = self.policy.configuration()
        self.permission = dict(
            action="service.connect", resource_kind="agent_service", resource_id="first",
            resource_version="a" * 64, constraint_revision=self.config["policy_id"],
        )
        for name, target in (("front", "first"), ("other", "second")):
            self.config["profiles"][name] = {
                "profile_digest": self.permission["resource_version"],
                "permissions": {
                    layer: [dict(self.permission, resource_id=target)]
                    for layer in ("caller", "service", "workload", "resource")
                },
            }
        self.policy.path.write_text(json.dumps(self.config))
        self.row = self.directory["principals"]["a"]
        self.task_profiles = self.row["profiles"]
        self.row["profiles"] = {}
        self.save()
        self.grants = {"front": {"actions": [], "permissions": [self.permission]}}

    async def change(self, **changes):
        revision = projection(self.identities, "a", "one")["revision"]
        return await update(self.console.store, self.identities, "a", revision, changes)

    async def connect(self, service="front", caller="a"):
        return await authorize_application(self.agents, self.tokens[caller], service)

    async def test_empty_then_bound_without_task_or_user_authority(self):
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
            await self.connect()
        with self.assertLogs(level="INFO") as logs:
            receipt = await self.change(profiles=self.grants)
            binding = await self.connect()
            identity = await self.client.get("/api/os/runtime/identity", headers=self.headers_for("a"))
            task = await self.client.post("/api/os/runtime/runs", headers=self.headers_for("a"), json={
                "profile_id": "review", "sample_id": "first-item", "goal": "review", "idempotency_key": "one",
            })
        self.assertEqual(identity.status_code, 200)
        self.assertEqual(task.status_code, 404)
        self.assertEqual(task.json()["detail"], "PROFILE_NOT_AVAILABLE")
        self.assertEqual(binding, dict(
            issuer="fixture:issuer", scope="one", application_id="a", revision=2,
            service="front", agent_id="first", profile_digest="a" * 64, policy_id="test-policy",
        ))
        observed = str((receipt, binding, identity.text, task.text, logs.output))
        for value in (self.tokens["a"], self.row["tokens"][0]["sha256"]):
            self.assertNotIn(value, observed)
        for target, caller in (("other", "a"), ("missing", "a"), ("front", "b")):
            with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
                await self.connect(target, caller)

    async def test_task_grant_blocks_service_only_until_removed(self):
        await self.change(profiles=self.task_profiles)
        await fixtures.PrincipalTests.submit_as(self, "a", "task")
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
            await self.connect()

        await self.change(profiles=self.grants)
        await self.connect()
        await self.change(profiles=self.grants | self.task_profiles)
        await fixtures.PrincipalTests.submit_as(self, "a", "mixed")
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
            await self.connect()
        receipt = await self.change(profiles=self.grants)
        self.assertEqual((await self.connect())["revision"], receipt["revision"])

    async def test_only_service_permissions_across_the_principal(self):
        front = self.grants["front"]
        for extra in (
            {"front": dict(front, actions=["run.read"])},
            {"review": {"actions": ["tool.approve"], "permissions": []}},
            {"front": dict(front, permissions=[self.permission, dict(self.permission, action="runtime.execute")])},
            {"other": dict(front, permissions=[dict(self.permission, resource_kind="runtime_profile")])},
        ):
            with self.subTest(extra=extra):
                await self.change(profiles=self.grants | extra)
                with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
                    await self.connect()

    async def test_object_and_management_grants_block_service(self):
        self.row["profiles"] = self.grants
        for extra in (
            {"objects": {"shared": ["artifact.read"]}},
            {"principal_management": {"b": ["principal.read"]}},
            {"object_publication": {"max_bytes": 1024}},
        ):
            with self.subTest(extra=extra), patch.dict(self.row, extra):
                self.save()
                with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
                    await self.connect()

    async def test_service_targets_can_be_revoked_independently(self):
        other = dict(actions=[], permissions=[dict(self.permission, resource_id="second")])
        await self.change(profiles=dict(self.grants, other=other))
        self.assertEqual((await self.connect())["agent_id"], "first")
        self.assertEqual((await self.connect("other"))["agent_id"], "second")
        await self.change(profiles=self.grants)
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
            await self.connect("other")
        self.assertEqual((await self.connect())["agent_id"], "first")

    async def test_deployment_identity_must_be_valid(self):
        await self.change(profiles=self.grants)
        for field, invalid in (("subject", None), ("actor", []), ("policy_id", "")):
            with self.subTest(field=field):
                self.policy.path.write_text(json.dumps({**self.config, field: invalid}))
                with self.assertRaisesRegex(RuntimeErrorCode, "INVALID_IDENTIFIER"):
                    await self.connect()

    async def test_disable_rotate_revoke_and_restore(self):
        await self.change(profiles=self.grants)
        await self.connect()
        await self.change(enabled=False)
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
            await self.connect()
        self.tokens["new"] = secrets.token_urlsafe(32)
        token = dict(self.row["tokens"][0], sha256=hashlib.sha256(self.tokens["new"].encode()).hexdigest())
        await self.change(enabled=True, tokens=[token])
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
            await self.connect()
        self.assertEqual((await self.connect(caller="new"))["revision"], 4)
        await self.change(profiles={})
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
            await self.connect(caller="new")
        await self.change(profiles=self.grants)
        self.assertEqual((await self.connect(caller="new"))["revision"], 6)
        await self.change(tokens=[dict(token, enabled=False)])
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
            await self.connect(caller="new")

    async def test_exact_permission_and_current_service_required(self):
        await self.change(profiles=self.grants)
        for key in self.permission:
            with self.subTest(key=key):
                bad = dict(self.permission, **{key: "other"})
                await self.change(profiles={"front": {"actions": [], "permissions": [bad]}})
                with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
                    await self.connect()
        await self.change(profiles=self.grants)
        profile = self.config["profiles"]["front"]
        for layer in profile["permissions"]:
            with self.subTest(layer=layer), patch.dict(profile["permissions"], {layer: []}):
                self.policy.path.write_text(json.dumps(self.config))
                with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
                    await self.connect()
        self.policy.path.write_text(json.dumps(self.config))
        agent = await self.agents.get(Agent, "first")
        agent.mode = "task"
        await self.agents.commit()
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
            await self.connect()
        await self.agents.delete(agent)
        await self.agents.commit()
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
            await self.connect()

    async def test_policy_replacement_cannot_silently_redirect(self):
        await self.change(profiles=self.grants)
        profile = self.config["profiles"]["front"]
        for override in (
            {"profile_digest": "b" * 64},
            {"enabled": False},
            {"permissions": self.config["profiles"]["other"]["permissions"]},
            {"permissions": dict(profile["permissions"], service=[
                self.permission, dict(self.permission, resource_id="second")
            ])},
        ):
            with self.subTest(override=override), patch.dict(profile, override):
                self.policy.path.write_text(json.dumps(self.config))
                with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
                    await self.connect()
        self.config["policy_id"] = "changed"
        self.policy.path.write_text(json.dumps(self.config))
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
            await self.connect()

    async def test_dedicated_cannot_use_legacy_connection(self):
        row = self.directory["principals"]["c"]
        self.row.update(profiles=self.grants)
        for purpose in ("application", "operator"):
            fixtures.dedicated(row, purpose)
            if purpose == "application":
                row.update(profiles=self.grants)
            self.save()
            self.assertEqual((await self.connect())["application_id"], "a")
            with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
                await self.connect(caller="c")
            row.update(profiles=dict(self.grants, other=self.grants["front"]))
            self.save()
            with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_PROVIDER_UNAVAILABLE"):
                await self.connect()

    def intake_fixture(self):
        source = SourceFixture()
        source.configure(self.root)
        store = {"address": "https://store.example", "token_file": str(self.root / "reader")}
        self.directory["oauth2"] = dict(source.config, secret_store=store)
        self.directory["oauth_intake"] = dict(
            writer=dict(store, token_file=str(self.root / "writer")), mount="sources",
            prefix="admission", timeout_seconds=2, max_source_ttl_seconds=3600,
        )
        return source

    async def test_dedicated_digest_never_forwarded_or_reassigned(self):
        from app.runtime.principals import FilePrincipals
        source = self.intake_fixture()
        provider = FilePrincipals(self.identities)
        reserved = self.row["tokens"][0]
        fixtures.dedicated(self.row)
        ordinary = self.directory["principals"]["b"]
        ref = dict(source.reference, sha256=reserved["sha256"])
        with patch("app.runtime.source_intake.SourceIntake.authenticate") as intake:
            for state in ({}, {"enabled": False}, {"tokens": [dict(reserved, enabled=False)]},
                          {"tokens": [dict(reserved, sha256="d"*64)], "retired": [ref["sha256"]]}):
                with patch.dict(self.row, state):
                    self.save()
                    with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
                        provider.authenticate(self.tokens["a"], "one")
                    with patch("app.runtime.principal_updates.stage_private") as stage:
                        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_PROVIDER_UNAVAILABLE"):
                            await update(self.console.store, self.identities, "b", 1, {"tokens": [reserved]})
                        stage.assert_not_called()
                    for target, changes in [(ordinary, dict(tokens=[reserved])), (ordinary, dict(upstream=ref)),
                                            (self.directory, dict(oauth_sources={"one": ref}))]:
                        with patch.dict(target, changes), self.assertRaises(RuntimeErrorCode):
                            self.save()
                            provider.document()
            intake.assert_not_called()

    async def test_unknown_app_token_never_reaches_oauth_intake(self):
        source = self.intake_fixture()
        self.row["profiles"] = self.grants
        self.save()
        await self.connect()
        self.tokens["unknown"] = secrets.token_urlsafe(32)
        self.tokens["oauth"] = source.access
        self.row.update(tokens=[], upstream=source.reference)
        self.save()
        with (
            patch("app.runtime.source_intake.SourceIntake.authenticate") as intake,
            patch("app.runtime.oauth_source.OAuthSource.current") as introspect,
        ):
            for caller in ("unknown", "oauth", "a"):
                with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
                    await self.connect(caller=caller)
            intake.assert_not_called()
            introspect.assert_not_called()

    async def test_credentials_and_provider_fail_closed(self):
        await self.change(profiles=self.grants)
        for token in ("", None, "无效", "x" * 16385):
            with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
                await authorize_application(self.agents, token, "front")
        with patch.object(settings, "runtime_scope", "elsewhere"):
            with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
                await self.connect()
        with patch.object(settings, "access_token", self.tokens["a"]):
            with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
                await self.connect()
        now = time.time()
        token = self.row["tokens"][0]
        for window in (dict(expires_at=now - 1), dict(not_before=now + 60)):
            await self.change(tokens=[dict(token, **window)])
            with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
                await self.connect()
        await self.change(tokens=[token], expires_at=now - 1)
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
            await self.connect()
        for raw in ("{", "{}", "null"):
            self.policy.path.write_text(raw)
            with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_PROVIDER_UNAVAILABLE"):
                await self.connect()
