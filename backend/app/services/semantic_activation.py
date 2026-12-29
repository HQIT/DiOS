"""Single-node evidence barrier for the managed knowledge provider. No public activation route."""

from contextlib import asynccontextmanager

from app.runtime.database import RuntimeErrorCode
from app.runtime.store import digest

from .knowledge_index import IndexJobs, binding, publication, require
from .knowledge_platform import PlatformProvider
from .semantic_execution import execution


async def _member(provider, c, source, status, principal):
    target = status["target"]
    obj = target["object_ref"]
    require(obj["kind"] == "file" and status["operation_id"] == status["run_id"])
    build = await provider.console.store._run(c, status["run_id"])
    require(not build["revoked"] and binding(build, principal)["target"] == target)
    event = await publication(c, status["run_id"])
    require(
        event
        and event["detail"]
        == {"state": "published", "receipt": status["receipt"], "attempt_id": status["attempt_id"]}
    )
    await IndexJobs(provider).guard(c, target)
    value = await provider.reader.objects._get(c, obj)
    policy = await provider.reader.policies.row(c, obj)
    receipt = status["receipt"]
    generation = (await provider.head(c, target))[2]
    require(policy and generation and generation == receipt["generation_id"] == source["generation_id"])
    proof = await provider.verification(c, receipt["verification_ref"])
    require(
        proof
        == {
            "target": target,
            "digest": value["descriptor"]["digest"],
            "complete": True,
            "queryable": True,
            "generation_id": generation,
            "attempt_id": status["attempt_id"],
            "invocation_id": receipt["invocation_id"],
        }
    )
    return {
        "digest": proof["digest"],
        "revision": policy["revision"],
        "current": {"target": target, "active_generation_id": generation},
    }


@asynccontextmanager
async def semantic_scope(console, gate, run_id, members, *, activation=None, intent=None, worker=None):
    """Hold existing scope serialization through the synchronous semantic commit."""
    require(console.principal and gate.store.db is console.db and gate.store.scope == console.scope)
    provider = PlatformProvider(console)
    origin = await console.authorize(run_id, "run.read")
    require(origin["input"]["principal"] == console.principal and not origin["revoked"]
            and not origin["cancel_requested"])
    async with execution(console, gate, origin, activation, intent, members, worker) as active:
        async with _verified(console, gate, provider, run_id, members, activation, intent, active) as result:
            yield result


@asynccontextmanager
async def _verified(console, gate, provider, run_id, members, activation, intent, active):
    if activation:
        async with console.db.read(console.scope) as c:
            tool = (await gate._row(c, run_id, activation))["tool_id"]
        current, reg = await gate._configuration(active[0], tool)
    async with console.db.transaction(console.scope) as c:
        run = await console.store._run(c, run_id)
        console.check_access(run, "run.read")
        require(
            not run["revoked"]
            and not run["cancel_requested"]
            and run["input"]["principal"] == console.principal
        )
        pinned = run["input"]["payload"]["sample"]["knowledge_sources"]
        require(members and all(source in pinned for source, _ in members))
        verified = {}
        for source, status in members:
            require(
                source["source_id"] not in verified
                and all(
                    status["target"][k] == source[k] for k in ("source_id", "source_revision", "object_ref")
                )
            )
            verified[source["source_id"]] = await _member(provider, c, source, status, console.principal)
        stamp = None
        if activation:
            call = await gate._row(c, run_id, activation)
            args = call["arguments"]
            require(
                call["state"] == "succeeded"
                and call["attempt_id"] == run["attempt_id"]
                and call["approval_state"] == ("consumed" if reg["approval_required"] else "not_required")
                and call["registration_digest"] == reg["digest"]
                and call["arguments_digest"] == digest(args)
                and reg["transport"] == "knowledge-local"
                and reg["name"] == "search_scoped"
                and reg["permission"]["action"] == "knowledge.search"
                and args["read_mode"] == "indexed"
                and all(s in args.get("sources", pinned) for s, _ in members)
            )
            await gate._approval_eligible(c, call, reg, await console.db.now(c))
            action = "activate"
            if "permit" in intent:
                permit = intent["permit"]
                require(permit["action"] in {"approve", "decide", "share", "supervise", "revoke", "publish"})
                if permit["action"] == "publish":
                    require(intent["publisher"] == permit["actor"] and intent["operation"] == permit["operation"])
                    if "approval_chain" in permit or "approval_chain" in intent:
                        chain = permit.get("approval_chain")
                        require(isinstance(chain, str) and len(chain) == 64 and chain == intent.get("approval_chain"))
                else:
                    require(set(intent) == {"permit"})
                    action = permit["action"]
            publish = dict(reg, permission=dict(reg["permission"], action="knowledge.semantic." + action))

            # Recheck evidence access and the requested action under the new grant.
            for registration, arguments in ((reg, args), (publish, intent)):
                live, _ = await gate._binding(c, *active, current, registration, await console.db.now(c))
                if registration.get("policy_evaluator"):
                    await gate._evaluate_policy(c, active[1], live, registration, arguments)
            if publish.get("policy_evaluator"):
                confirmed, _ = await gate._binding(c, *active, current, publish, await console.db.now(c))
                require(confirmed == live)
            stamp = {
                "run": active[0],
                "attempt": active[1],
                "origin": run_id,
                "invocation": call["id"],
                "authorization": live["authorization_ref"],
                "policy": live["policy_digest"],
                "members": digest(verified),
                "intent": intent,
            }
        yield verified, stamp


class SemanticBarrier:
    """Bind a configured service identity to verified work evidence."""

    def __init__(self, console, gate, *, worker=None):
        self.worker = worker
        self.console, self.gate = console, gate

    @asynccontextmanager
    async def __call__(self, scope, intent):
        identity = scope["identity"]
        require(identity and all(self.console.principal.get(k) == v for k, v in identity.items()))
        require(bool(intent) == bool(scope["invocation"]))
        if scope.get("permit"):
            require(intent.get("permit") == scope["permit"] and scope["permit"]["work"] == scope["work"])
        elif intent:
            require("permit" not in intent)
        try:
            async with semantic_scope(
                self.console, self.gate, scope["run"],
                [(source, status) for source, status, _ in scope["members"]],
                activation=scope["invocation"], intent=intent, worker=self.worker,
            ) as result:
                yield result
        except RuntimeErrorCode as exc:
            if exc.code.endswith(("_DENIED", "_REVOKED", "_EXPIRED")):
                raise PermissionError from None
            raise
