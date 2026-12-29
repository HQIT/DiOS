"""Verify one turn. Deployment, caller and acceptance facts come from trusted code."""

import asyncio
import hashlib
from copy import deepcopy

from sqlalchemy import select

from app.config import settings
from app.runtime.database import RuntimeErrorCode
from app.runtime.delegation_identity import validate_chain
from app.runtime.delegation_identity_schema import issuers, check
from app.runtime.delegations import Delegations, evaluate, lineage, receipt
from app.runtime.store import digest, identifier
from app.runtime.work_policy import FileWorkPolicy, permission
from .service_app_binding import _ApplicationPrincipals, authorize_application


def require(condition):
    if not condition:
        raise RuntimeErrorCode("AUTH_DELEGATION_BINDING_MISMATCH")


def identities(person, application, scope, now):
    provider = FileWorkPolicy(settings.runtime_policy_file).identity_provider()
    require(provider is not None)
    provider = _ApplicationPrincipals(provider.path)
    bindings = [provider.authenticate(token, scope) for token in (person, application)]
    document = provider.document()
    deadlines = []
    for token, binding in zip((person, application), bindings):
        row = document["principals"].get(binding["id"])
        require(row and row["enabled"] and provider.binding(document, binding["id"], row) == binding)
        hashed = hashlib.sha256(token.encode()).hexdigest()
        credential = next((t for t in row["tokens"] if t["sha256"] == hashed), None)
        require(credential and credential["enabled"] and credential["not_before"] <= now)
        deadlines.extend([row["expires_at"], credential["expires_at"]])
    return str(provider.path), *bindings, min(deadlines)


async def derive(store, sessions, trust, *, application, person, reference, turn,
                 accepted=None, callback=None):
    """Fresh sessions for the Agent DB. The scope must identify one organization."""
    identifier(turn)
    identifier(reference)
    trust = deepcopy(trust)
    scope = store.scope
    binding = trust["binding"]
    service = binding["service"]
    require(scope == settings.runtime_scope == binding["scope"])
    if callback is not None:
        require(accepted is not None and callback and callback == trust["callback"])
    profile = dict(binding, profile_id=service)
    rights = [permission(profile, action) for action in ("execute", "accept_result")]

    async def snapshot(c):
        chain = await lineage(c, scope, reference)
        require(len(chain) > 1 and Delegations.public(chain[0]) == trust["root"])
        require(await check(c))
        records = (await c.execute(select(issuers).where(
            issuers.c.scope == scope, issuers.c.delegation_ref.in_([x["id"] for x in chain])
        ))).mappings()
        sources = {x["delegation_ref"]: dict(x) for x in records}
        require(set(sources) == {link["id"] for link in chain[1:]})
        require([sources[x["id"]]["principal"] for x in chain[1:]] == trust["issuers"])
        async with sessions() as db:
            require(await authorize_application(db, application, service) == binding)
        path, user, app, deadline = await asyncio.to_thread(
            identities, person, application, scope, await store.db.now(c)
        )
        require(user == trust["person"] and user["issuer"] == app["issuer"] == binding["issuer"])
        require(user["id"] != app["id"] == binding["application_id"] and app["revision"] == binding["revision"])
        require(chain[-1]["actor_ref"] == app["actor"])
        for index, link in enumerate(chain):
            require(link["subject_ref"] == user["subject"] and link["audience"] == user["audience"]
                    and link["depth"] == index and link["policy_evaluator"] == trust["evaluator"]
                    and link["state"] == "active" and all(p in link["permissions"] for p in rights))
            if index:
                source = sources[link["id"]]
                require(source["provider_path"] == path and source["profile_id"] == service
                        and source["principal"]["actor"] == chain[index - 1]["actor_ref"]
                        and source["principal"]["issuer"] == binding["issuer"])
            deadline = min(deadline, link["expires_at"])
        return chain, dict(turn=turn, application=binding, person=user, actor=app["actor"],
                           delegation=digest([chain, sources, trust["callback"]]), expires_at=deadline)

    async with store.db.transaction(scope) as c:
        chain, identity = await snapshot(c)
        require(accepted is None or identity == accepted)
        proof = receipt(chain, turn, identity["person"]["subject"], identity["actor"], scope)
        for right in rights:
            await evaluate(c, store.db, scope, reference, proof, chain, right, trust["evaluator"])
    # Re-open both views after external policy waits. This is not a dispatch grant.
    async with store.db.transaction(scope) as c:
        current, checked = await snapshot(c)
        require(checked == identity)
        await validate_chain(c, scope, current)
        require(checked["expires_at"] > await store.db.now(c))
        return checked
