"""Real delegation API and OPA, with separately authenticated local subjects."""
import asyncio
import json
from unittest.mock import patch

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.runtime.database import RuntimeErrorCode
from app.runtime.delegation_identity_schema import issuers
from app.runtime.delegation_schema import links
from app.runtime.policy_evaluator import OpaEvaluator
from app.runtime.principals import FilePrincipals
from app.runtime.work_policy import permission
from app.services.service_app_binding import authorize_application
import test_runtime_delegation_identity as identity
import test_runtime_delegated_submission as submitted
import test_service_app_binding as services


class ServiceDelegationTests(identity.DelegationIdentityTests):
    async def prepare_service(self):
        from app.services.service_delegation import derive
        evaluator = self.config
        await services.ServiceBindingTests.install_services(self, self.scope)
        self.sessions = async_sessionmaker(self.agents.bind)
        rows = self.directory["principals"]
        rows["peer"]["profiles"] = {"front": dict(actions=[], permissions=[self.permission])}
        profile = dict(self.config["profiles"]["front"], policy_id=self.config["policy_id"], profile_id="front")
        rights = [permission(profile, action) for action in ("execute", "accept_result")]
        rows["issuer"]["profiles"] = {"front": dict(actions=["delegation.issue"], permissions=rights)}
        self.save_identity()
        self.anchor = await self.manager.issue("root", subject=rows["issuer"]["subject"],
            actor=rows["issuer"]["actor"], permissions=rights, expires_at=self.deadline, policy_evaluator=evaluator)
        self.link = await self.issue_api(dict(self.body, profile_id="front", permissions=rights,
            parent_ref=self.anchor["id"], actor=rows["peer"]["actor"]))
        self.options = dict(application=self.tokens["peer"], person=self.tokens["issuer"],
                            reference=self.link["id"], turn="turn-1")
        self.trust = dict(binding=await authorize_application(self.agents, self.tokens["peer"], "front"),
                          person=FilePrincipals(self.identity_path).authenticate(self.tokens["issuer"], self.scope),
                          root=self.anchor, evaluator=evaluator, callback="platform")

        self.trust["issuers"] = [self.trust["person"]]

        async def run(**changes):
            return await derive(self.store, self.sessions, self.trust, **{**self.options, **changes})
        self.derive = run

    async def test_recheck_and_correlate(self):
        await self.prepare_service()
        before = await submitted.DelegatedSubmissionTests.count_runs(self)
        accepted = await self.derive()
        self.assertEqual(accepted["expires_at"], self.link["expires_at"])
        for token in self.tokens.values():
            self.assertNotIn(token, json.dumps(accepted))
        self.assertEqual(await self.derive(accepted=accepted, callback="platform"), accepted)
        results = await asyncio.gather(self.derive(accepted=accepted),
            self.derive(accepted=accepted, person=self.tokens["peer"]), return_exceptions=True)
        self.assertEqual(results[0], accepted)
        self.assertIsInstance(results[1], RuntimeErrorCode)
        for attempt in [dict(callback="platform"), dict(accepted=accepted, callback="wrong"),
                        dict(accepted=accepted, turn="another"), dict(accepted=dict(accepted, actor="other")),
                        dict(reference=self.anchor["id"]), dict(person=""), dict(reference=self.chain[-1]["id"])]:
            with self.assertRaises(RuntimeErrorCode):
                await self.derive(**attempt)
        self.assertEqual(await submitted.DelegatedSubmissionTests.count_runs(self), before)

    async def test_issuer_or_chain_mismatch(self):
        await self.prepare_service()
        with patch.dict(self.trust, issuers=[]), self.assertRaises(RuntimeErrorCode):
            await self.derive()
        for field in ("scope", "agent_id", "application_id", "revision", "profile_digest", "policy_id"):
            with patch.dict(self.trust["binding"], {field: "wrong"}), self.assertRaises(RuntimeErrorCode):
                await self.derive()
        for change in (dict(audience="bad"), dict(state="revoked"), dict(permissions=[]), dict(expires_at=1)):
            async with self.db.transaction(self.scope) as c:
                await c.execute(links.update().where(links.c.id == self.anchor["id"]).values(**change))
            with self.assertRaises(RuntimeErrorCode):
                await self.derive()
            async with self.db.transaction(self.scope) as c:
                await c.execute(links.update().where(links.c.id == self.anchor["id"]).values(**self.anchor))
        async with self.db.transaction(self.scope) as c:
            await c.execute(issuers.delete().where(issuers.c.delegation_ref == self.link["id"]))
        with self.assertRaises(RuntimeErrorCode):
            await self.derive()

    async def test_wait_revoked_signer_is_persistent(self):
        await self.prepare_service()
        accepted = await self.derive()
        original = OpaEvaluator.evaluate

        async def revoke(instance, *args):
            result = await original(instance, *args)
            self.directory["principals"]["issuer"]["revision"] += 1
            self.save_identity()
            return result

        with patch.object(OpaEvaluator, "evaluate", revoke), self.assertRaises(RuntimeErrorCode):
            await self.derive(accepted=accepted)
        self.assertFalse((await self.manager.show(self.link["id"]))["effective"])

    async def test_opa_wait_rechecks_token_and_release(self):
        await self.prepare_service()
        original = OpaEvaluator.evaluate
        files = [(self.identity_path, self.directory["principals"]["peer"]["tokens"][0], "enabled", False),
                 (self.policy.path, self.config, "policy_id", "next")]
        for path, target, key, value in files:
            async def changed(instance, *args):
                result = await original(instance, *args)
                with patch.dict(target, {key: value}):
                    path.write_text(json.dumps(self.config if target is self.config else self.directory))
                return result
            with patch.object(OpaEvaluator, "evaluate", changed), self.assertRaises(RuntimeErrorCode):
                await self.derive()
            self.save_identity()
