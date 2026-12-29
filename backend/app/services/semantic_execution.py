"""Worker-owned, single-operation authorization for the semantic provider."""
from contextlib import asynccontextmanager
from uuid import uuid4

from app.runtime.authorization import authorize_work
from app.runtime.database import RuntimeErrorCode
from app.runtime.result_contract import validate_result
from app.runtime.store import digest, encoded
from app.runtime.work_authorizations import WorkAuthorizationVerifier

from .knowledge_index import require


@asynccontextmanager
async def execution(console, gate, origin, invocation, intent, members, worker):
    if not invocation:
        yield None
        return
    data = origin["input"]
    require(worker and not data.get("parent_execution") and not data.get("revision_ref"))
    store = console.store
    # Each retry needs fresh authority. The provider deduplicates the business operation.
    evidence = dict(origin=origin["id"], invocation=invocation, intent=digest(intent),
                    sources=digest([source for source, _ in members]))
    ticket = uuid4().hex
    submitted = await console.submit(
        data["runtime_profile"], None, "Authorize semantic operation", "semantic-" + ticket,
        input_payload=dict(id=ticket, name="knowledge-semantic", **evidence),
        transport_binding=dict(contract="dios.knowledge-semantic/v1", inline=True, **evidence),
        expected_profile_digest=data["profile_digest"], delegation_ref=data.get("delegation_ref"),
    )
    rid = submitted["id"]
    try:
        attempt = await store.claim(*worker, inline_run_id=rid)
        require(attempt, "WORKER_UNAVAILABLE")
    except BaseException:
        await store.cancel(rid, submitted["version"])
        raise
    owner = (rid, attempt["id"], *worker, attempt["epoch"])
    session = "semantic-" + attempt["id"]
    committed = False
    try:
        run = await store.get(rid)
        require(run["input"]["work_authorization_ref"] != data["work_authorization_ref"])
        verifier = WorkAuthorizationVerifier(store, gate.policy)
        await authorize_work(store, run, attempt, "execute", session_id=session, verifier=verifier)
        await store.report(*owner, 1, "preparing", session_id=session)
        validate_result(run["input"], evidence)
        yield rid, attempt["id"], session
        committed = True
        await store.report(*owner, 2, "validating", session_id=session)
        await authorize_work(store, run, attempt, "accept_result", session_id=session, verifier=verifier)
        receipt = encoded(evidence)
        blob = console.provider.put([receipt])
        await store.complete(*owner, console.provider, blob.key, lambda chunks: b"".join(chunks) == receipt)
    except BaseException as exc:
        code = exc.code if isinstance(exc, RuntimeErrorCode) else "SEMANTIC_COMMIT_FAILED"
        if committed:
            await store.mark_unknown(owner, code)
        else:
            await store.finish_failed(owner, code)
        raise
