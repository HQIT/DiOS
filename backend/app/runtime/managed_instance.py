"""Release and reassign only confirmed, fenced, attempt-isolated instances."""
import asyncio
from contextlib import suppress

from sqlalchemy import select

from .adapter import bind_attempt
from .database import RuntimeErrorCode
from .execution_revisions import load_profile
from .lifecycle import admission
from .schema import attempts, runs, workers
from .store import runtime_handle
from .work_auth_schema import work


async def _enabled(c, store, a):
    return await admission(c, store.scope) and (await c.execute(
        select(workers.c.id).join(runs, runs.c.scope == workers.c.scope).where(
            workers.c.id == a["worker_id"], workers.c.instance == a["worker_instance"],
            workers.c.draining.is_(False), runs.c.scope == store.scope, runs.c.id == a["run_id"],
            runs.c.revoked.is_(False), runs.c.authorization_epoch == a["authorization_epoch"],
        ))).first() is not None


def _instances(scope, refs, adapter, boot):
    launch = attempts.c.remote["launch"]
    return select(attempts).join(runs, runs.c.id == attempts.c.run_id).join(
        workers, workers.c.id == attempts.c.worker_id).where(
        runs.c.scope == scope, runs.c.input["revision_ref"].as_string().in_(refs),
        runs.c.state == "succeeded", runs.c.attempt_id == attempts.c.id,
        attempts.c.state == "completed", attempts.c.remote["managed_receipt"].as_string().is_not(None),
        launch["adapter"].as_string() == adapter.name, launch["worker_boot_id"].as_string() == boot,
    )


def _matches(a, obs):
    return (obs.handle == runtime_handle(a) and obs.process_instance
            and obs.process_instance == a["process_instance"]
            and obs.runtime_host == a["remote"]["runtime"]["runtime_host"])


async def _change(c, a, disposition, **details):
    # A delayed release or expiry pass must never retire an already consumed instance.
    updated = await c.execute(attempts.update().where(
        attempts.c.id == a["id"],
        attempts.c.remote["disposition"].as_string() == a["remote"].get("disposition"),
    ).values(remote=dict(a["remote"], disposition=disposition, **details)))
    return updated.rowcount == 1


async def _retire(store, adapter, a):
    if a["remote"].get("disposition") != "retiring":
        async with store.db.transaction(store.scope) as c:
            if not await _change(c, a, "retiring"):
                return
    handle = runtime_handle(a)
    obs = await asyncio.wait_for(adapter.observe(handle), 5)
    if obs.state != "absent" or obs.alive or obs.handle != handle:
        if not _matches(a, obs):
            raise RuntimeErrorCode("PROCESS_CHANGED")
        if obs.alive:
            obs = await asyncio.wait_for(adapter.stop(handle), 5)
        if not _matches(a, obs) or obs.alive or obs.state not in {"exited", "dead"}:
            raise RuntimeErrorCode("PROCESS_EXIT_NOT_CONFIRMED")
        await asyncio.wait_for(adapter.remove(handle), 5)
    async with store.db.transaction(store.scope) as c:
        await _change(c, dict(a, remote=dict(a["remote"], disposition="retiring")), "removed")


async def release_instance(store, adapter, attempt):
    run = await store.get(attempt["run_id"])
    a = next(x for x in run["attempts"] if x["id"] == run["attempt_id"])
    remote = a["remote"]
    if (run["state"] != "succeeded" or a["state"] != "completed" or any(a[k] != attempt[k] for k in
            ("id", "worker_id", "worker_instance", "epoch", "process_instance", "session_id"))
            or runtime_handle(a) != runtime_handle(attempt)
            or not remote.get("managed_receipt") or not remote.get("managed_artifact_id")
            or remote["launch"]["adapter"] != adapter.name):
        raise RuntimeErrorCode("RESULT_BINDING_MISMATCH")
    if remote.get("disposition"):
        return
    handle = runtime_handle(a)
    if callable(getattr(adapter, "release", None)):
        try:
            receipt = remote["managed_receipt"]
            result = await asyncio.wait_for(adapter.release(handle, a["session_id"], receipt), 5)
            raw, _, spec, _, secrets = await load_profile(store.db, store.scope, run["input"]["revision_ref"])
            policy = raw.get("instance_policy")
            if (result == dict(run_id=run["id"], attempt_id=a["id"], session_id=a["session_id"],
                               status="released", evidence=[receipt])
                    and policy and remote["launch"]["worker_boot_id"] != "unknown"
                    and not spec.mounts
                    and (not (secrets or raw.get("tool_channel")) or (
                        getattr(adapter, "resident_jsonl", False)
                        and "resident-tools-v1" in raw["agent_adapter"]["requires"]))
                    and callable(getattr(adapter, "reuse", None))):
                obs = await asyncio.wait_for(adapter.observe(handle), 5)
                if _matches(a, obs) and obs.alive and obs.state == "idle":
                    until = a["finished_at"] + policy["idle_seconds"] if policy["mode"] == "warm" else None
                    async with store.db.transaction(store.scope) as c:
                        if (await _enabled(c, store, a)
                                and (until is None or until > await store.db.now(c))):
                            await _change(c, a, "ready", idle_until=until)
                            return
        except (RuntimeErrorCode, ConnectionError, TimeoutError):
            pass
    # A failed retirement leaves the Agent occupied. Maintenance retries it.
    with suppress(RuntimeErrorCode, ConnectionError, TimeoutError):
        await _retire(store, adapter, a)


async def take_instance(worker, binding, ref, catalog_digest=None):
    """Claim already holds the Agent. Reserve its clean process only after fresh authorization."""
    store = worker.store
    async with store.db.transaction(store.scope) as c:
        run, current, now = await store._owned(c, *binding, authorize=True)
        if not await _enabled(c, store, current) or worker.stopping:
            raise RuntimeErrorCode("WRITE_DRAINING")
        query = _instances(store.scope, [ref], worker.adapter, worker.boot_id).where(
            runs.c.input["agent_ref"].as_string() == run["input"]["agent_ref"],
            attempts.c.remote["disposition"].as_string() == "ready",
        )
        old = (await c.execute(query.limit(1))).mappings().first()
        if not old:
            return None
        until = old["remote"]["idle_until"]
        subjects = (await c.execute(select(work.c.subject, work.c.actor, work.c.policy_digest,
            runs.c.input["work_scope_digest"].as_string()).join(runs, runs.c.id == work.c.run_id).where(
            work.c.scope == store.scope, work.c.run_id.in_([old["run_id"], run["id"]])))).all()
        if (old["remote"]["launch"].get("tool_catalog") == catalog_digest
                and len(subjects) == 2 and subjects[0] == subjects[1] and await _enabled(c, store, old)
                and (until is None or until > now)):
            if not await _change(c, old, "consumed"):
                raise RuntimeErrorCode("STALE_OWNER")
            # Persist transfer intent together with the reservation, before any backend call.
            current["remote"].update(runtime_instance_id=runtime_handle(old), previous_attempt_id=old["id"],
                                     launch=dict(old["remote"]["launch"]))
            current["process_instance"] = old["process_instance"]
            await c.execute(attempts.update().where(attempts.c.id == current["id"]).values(
                remote=current["remote"], process_instance=current["process_instance"]))
            return current, dict(old)
    await _retire(store, bind_attempt(worker.adapter, old), old)
    if (await store.get(old["run_id"]))["attempts"][-1]["remote"].get("disposition") != "removed":
        raise RuntimeErrorCode("PROCESS_EXIT_NOT_CONFIRMED")
    return None


async def reuse_instance(worker, adapter, previous, spec, binding):
    # The bound backend must atomically check the previous owner and process on transfer.
    handle = runtime_handle(previous)
    observer = bind_attempt(worker.adapter, previous) if getattr(adapter, 'resident_jsonl', False) else adapter
    obs = await observer.observe(handle)
    if not _matches(previous, obs) or not obs.alive or obs.state != "idle":
        raise RuntimeErrorCode("PROCESS_CHANGED")
    store = worker.store
    async with store.db.read(store.scope) as c:
        until = previous["remote"]["idle_until"]
        _, current, now = await store._owned(c, *binding, authorize=True)
        if (worker.stopping or not await _enabled(c, store, current) or not await _enabled(c, store, previous)
                or (until is not None and until <= now)):
            raise RuntimeErrorCode("STALE_OWNER")
    obs = await adapter.reuse(handle, spec, previous)
    if not _matches(previous, obs):
        raise RuntimeErrorCode("PROCESS_CHANGED")
    return obs


async def maintain_instances(worker, limit):
    """Resume interrupted cleanup and collect idle processes. Never dispatch on recovery."""
    store = worker.store
    if not worker.revision_ref or not callable(getattr(worker.adapter, "bind_attempt", None)):
        return
    async with store.db.read(store.scope) as c:
        state = attempts.c.remote["disposition"].as_string()
        expired = (attempts.c.remote["idle_until"].as_float() <= await store.db.now(c)) | workers.c.draining | runs.c.revoked
        if not await admission(c, store.scope):
            expired = True
        query = _instances(store.scope, worker._revisions, worker.adapter, worker.boot_id).where(
            state.is_(None) | (state == "retiring") | ((state == "ready") & expired))
        rows = (await c.execute(query.limit(limit))).mappings().all()
    async def maintain(a):
        try:
            adapter = bind_attempt(worker.adapter, a)
            if a["remote"].get("disposition"):
                await _retire(store, adapter, a)
            else:
                await release_instance(store, adapter, a)
        except (RuntimeErrorCode, ConnectionError, TimeoutError):
            # Keep the original binding occupied until a later maintenance pass.
            return
    await asyncio.gather(*(maintain(a) for a in rows))
