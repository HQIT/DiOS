"""Native caller ownership and recovery of interrupted shared-service requests."""

import asyncio
import hashlib
import os
from datetime import UTC, datetime
from uuid import uuid4

import anyio
from sqlalchemy import select

from app.config import settings
from app.models.tables import (
    A2ATask,
    ManagedServiceCall,
    ManagedServiceOwner,
    ManagedServiceResult,
)
from app.runtime.database import RuntimeErrorCode
from app.runtime.store import TERMINAL, RuntimeStore, digest, runs
from app.services import managed_admission, managed_runtime


class CallOwner:
    def __init__(self, *, registration=None):
        self.store = registration
        self.confirmed = False
        self.id = "s" + uuid4().hex[1:] if registration else uuid4().hex
        self.lock = managed_runtime.exclusive("service-call:" + self.id)
        self.closed = False
        self.started = False
        self.closing = asyncio.Lock()

    async def begin(self, db, agent_id, *, task_id=None):
        await self.lock.__aenter__()
        try:
            if self.store:
                self.origin = self._domain(db)
            await managed_admission.begin_call(
                db, agent_id, task_id=task_id, owner_id=self.id
            )
            self.started = True
        except BaseException:
            await self.lock.__aexit__(None, None, None)
            raise
        return self.id

    def _domain(self, db):
        root = settings.managed_runtime_lock_dir or settings.workspace_root / "managed-runtime-locks"
        key = hashlib.sha256(("service-call:" + self.id).encode()).hexdigest()
        stats = [os.stat(path, follow_symlinks=False) for path in (root, os.path.join(root, key + ".lock"))]
        return self.id, db.bind, self.store.db.engine, settings.runtime_scope, [(s.st_dev, s.st_ino) for s in stats]

    async def submit(self, store, revision_ref, policy, request):
        """Register immutable call identity. Only the live caller retains the HTTP body."""
        from app.db.database import async_session
        from app.runtime.adapter_contract import require_adapter
        from app.runtime.execution_revisions import load_profile
        from app.runtime.principals import admit

        async with self.closing:
            if not self.started or self.closed or self.store is not store or store.scope != settings.runtime_scope:
                raise RuntimeErrorCode("SERVICE_CALL_NOT_ACTIVE")
            raw, name, spec, _, refs = await load_profile(store.db, store.scope, revision_ref)
            if raw["bridge"] != "service-http-v1":
                raise RuntimeErrorCode("SERVICE_PROFILE_INVALID")
            require_adapter(raw, raw["package_lock"], payload=request)
            binding = {"protocol": raw["bridge"], "call_id": self.id, "request_digest": digest(request)}

            async def authorize():
                async with async_session() as db:
                    if self.origin != self._domain(db):
                        raise RuntimeErrorCode("SERVICE_CALL_OWNERSHIP_UNVERIFIED")
                    await managed_admission.validate_owned_call(db, self.id, raw["agent_adapter"]["agent_ref"])
                return await asyncio.to_thread(admit, policy, name, spec.fingerprint(), refs)

            async def recheck(c, existing=None):
                if (await authorize())["policy_digest"] != grant["policy_digest"]:
                    raise RuntimeErrorCode("WORK_POLICY_CHANGED")
                if existing is not None:
                    from app.runtime.work_auth_schema import work
                    if not self._matches(existing):
                        raise RuntimeErrorCode("IDEMPOTENCY_CONFLICT")
                    valid = select(work.c.id).where(work.c.scope == store.scope, work.c.run_id == existing["id"],
                        work.c.id == existing["input"]["work_authorization_ref"], work.c.state == "active",
                        work.c.authorization_epoch == existing["authorization_epoch"], work.c.expires_at > await store.db.now(c))
                    if existing["cancel_requested"] or existing["revoked"] or not await c.scalar(valid):
                        raise RuntimeErrorCode("AUTH_REVOKED")

            grant = await authorize()
            value = {"runtime_profile": name, "profile_digest": spec.fingerprint(), "transport_binding": binding}
            run = await store.submit(
                "service:" + self.id, value, authorization=grant, revision_ref=revision_ref, admission_guard=recheck, service_call=self
            )
            self.confirmed = True
            return run

    def _matches(self, run):
        return (getattr(self, "receipt", None) == (run["id"], run["input_digest"])
                and digest(run["input"]) == run["input_digest"])

    async def _withdraw(self, db, call):
        from app.runtime.remote_control import TransactionView
        from app.runtime.work_authorizations import close

        store = self.store
        if not call or self.origin != self._domain(db) or call.id != self.id or store.scope != call.scope:
            return False
        owner = await db.get(ManagedServiceOwner, call.id)
        if (not owner or owner.scope != call.scope or call.state != "active"
                or call.dispatched or await db.get(ManagedServiceResult, call.id)):
            return False
        target = call.agent_id
        await managed_admission.assert_not_restoring(db)
        await db.rollback()
        async with store.db.transaction(store.scope) as c:
            query = select(runs).where(runs.c.scope == store.scope, runs.c.idempotency_key == "service:" + self.id)
            run = (await c.execute(query)).mappings().one_or_none()
            if (not run or self.origin != self._domain(db) or not self._matches(run)
                    or run["input"].get("agent_ref") != target):
                return False
            bound = RuntimeStore(TransactionView(store.db, c, store.scope), store.scope)
            result = await bound.cancel(run["id"], run["version"])
            if result["state"] not in TERMINAL:
                await close(c, run)
        return True

    async def close(self, error="SERVICE_CALL_INTERRUPTED"):
        # Starlette uses level cancellation; complete persistence before releasing
        # the lock. A process kill releases the native lock for the reconciler.
        with anyio.CancelScope(shield=True):
            async with self.closing:
                if self.closed or not self.started:
                    return
                try:
                    if self.store:
                        return await interrupted(self.id, error, self)
                    await interrupted(self.id, error)
                finally:
                    self.closed = True
                    await self.lock.__aexit__(None, None, None)


def reply_content(data):
    """A transport-level success must still contain a complete textual result."""
    try:
        choice = data["choices"][0]
        content = choice["message"]["content"]
        valid = (
            isinstance(content, str)
            and bool(content.strip())
            and choice.get("finish_reason") in {None, "stop"}
        )
    except (KeyError, IndexError, TypeError, AttributeError):
        valid = False
    if not valid:
        raise RuntimeErrorCode("SERVICE_RESULT_INCOMPLETE")
    return content


async def interrupted(call_id, error, original=None):
    from app.db.database import async_session
    from app.services.e2ag_tool_gateway import revoke_task_grants

    async with async_session() as db:
        if original and not await original._withdraw(db, await db.get(ManagedServiceCall, call_id)):
            return "unknown"
        call = await managed_admission.finish_in_session(db, call_id, error=error)
        if call.task_id and call.state in {"unknown", "failed"}:
            task = await db.get(A2ATask, call.task_id)
            if task and task.status in {"working", "submitted"}:
                task.error = call.error
                task.updated_at = call.updated_at
                if call.state == "failed":
                    task.status = "failed"
                await revoke_task_grants(db, task.id)
        await db.commit()
        return call.state


async def reconcile(call_id, *, original=None):
    from app.services.managed_admission import assert_not_restoring
    from app.db.database import async_session
    from app.services import managed_service_results
    from app.services.e2ag_tool_gateway import revoke_task_grants

    if call_id.startswith("s"):
        async with async_session() as db:
            if not original or original.id != call_id or original.origin != original._domain(db):
                return "unknown"
    try:
        async with managed_runtime.exclusive("service-call:" + call_id):  # noqa: SIM117 - keep lock and DB lifetimes explicit
            async with async_session() as db:
                await assert_not_restoring(db)
                owner = await db.get(ManagedServiceOwner, call_id)
                call = await db.get(ManagedServiceCall, call_id)
                if (
                    not owner
                    or owner.scope != settings.runtime_scope
                    or not call
                    or call.scope != settings.runtime_scope
                ):
                    raise RuntimeErrorCode("SERVICE_CALL_OWNERSHIP_UNVERIFIED")
                if call.state not in {"active", "unknown"}:
                    return call.state
                if await db.get(ManagedServiceResult, call_id):
                    # Release this read transaction before the atomic projection.
                    await db.rollback()
                    return await managed_service_results.apply(call_id)
                if call_id.startswith("s"):
                    await db.rollback()
                    return await interrupted(call_id, "SERVICE_CALL_OWNER_LOST_BEFORE_DISPATCH", original)
                if call.state == "unknown":
                    return "unknown"
                call.state = "unknown" if call.dispatched else "failed"
                call.error = (
                    "SERVICE_CALL_OWNER_LOST_AFTER_DISPATCH"
                    if call.dispatched
                    else "SERVICE_CALL_OWNER_LOST_BEFORE_DISPATCH"
                )
                call.updated_at = datetime.now(UTC)
                if call.task_id:
                    task = await db.get(A2ATask, call.task_id)
                    if task and task.status in {"working", "submitted"}:
                        task.error = call.error
                        task.updated_at = call.updated_at
                        if not call.dispatched:
                            task.status = "failed"
                        await revoke_task_grants(db, task.id)
                await db.commit()
                return call.state
    except RuntimeErrorCode as exc:
        if exc.code == "RUNTIME_OPERATION_IN_PROGRESS":
            return "owned"
        raise


async def batch(cursor="", limit=32):
    from app.db.database import async_session

    async with async_session() as db:
        ids = (
            await db.scalars(
                select(ManagedServiceCall.id)
                .join(
                    ManagedServiceOwner,
                    ManagedServiceOwner.call_id == ManagedServiceCall.id,
                )
                .outerjoin(
                    ManagedServiceResult,
                    ManagedServiceResult.call_id == ManagedServiceCall.id,
                )
                .where(
                    ManagedServiceCall.scope == settings.runtime_scope,
                    ManagedServiceOwner.scope == settings.runtime_scope,
                    (
                        (ManagedServiceCall.state == "active")
                        | (
                            (ManagedServiceCall.state == "unknown")
                            & ManagedServiceResult.applied.is_(False)
                        )
                    ),
                    ManagedServiceCall.id > cursor,
                )
                .order_by(ManagedServiceCall.id)
                .limit(limit)
            )
        ).all()
    results = {}
    for call_id in ids:
        try:
            results["service:" + call_id] = await reconcile(call_id)
        except Exception as exc:  # noqa: BLE001 - one unavailable provider must not starve later calls
            results["service:" + call_id] = (
                exc.code if isinstance(exc, RuntimeErrorCode) else type(exc).__name__
            )
    return results, ids[-1] if len(ids) == limit else ""
