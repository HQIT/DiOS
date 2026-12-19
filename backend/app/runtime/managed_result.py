"""Receipt checks for trusted, attempt-bound adapters. Never read adapter storage."""
import asyncio
import re

from .authorization import authorize_work
from .bridge import JsonlBridge
from .database import RuntimeErrorCode
from .store import bounded, digest, encoded, runtime_handle


def validate_snapshot(run, a, snapshot, frame=None):
    launch = a["remote"].get("launch", {})
    if (not run["input"].get("agent_ref") or not run["input"].get("work_authorization_ref")
            or not a["remote"].get("runtime_instance_id") or not a["process_instance"]
            or launch.get("managed_result") is not True or launch.get("handle") != runtime_handle(a)
            or not a["session_id"] or not isinstance(snapshot, dict)
            or (snapshot.get("run_id"), snapshot.get("attempt_id"), snapshot.get("session_id"))
            != (run["id"], a["id"], a["session_id"])):
        raise RuntimeErrorCode("RESULT_BINDING_MISMATCH")
    bounded(snapshot, 65536)
    output = snapshot.get("output_sha256")
    if not isinstance(output, str) or not re.fullmatch("[0-9a-f]{64}", output):
        raise RuntimeErrorCode("RESULT_DIGEST_MISMATCH")
    receipt = "sha256:" + digest([run["id"], a["id"], digest(run["input"].get("payload", {})),
                                  a["session_id"], output])
    if frame is None:
        if snapshot.get("status") != "failed" or not snapshot.get("error_code"):
            raise RuntimeErrorCode("RESULT_INCOMPLETE")
        evidence = snapshot.get("evidence")
    else:
        if (snapshot.get("status") != "completed" or not JsonlBridge.valid_result(frame)
                or encoded(snapshot.get("result")) != encoded(frame)):
            raise RuntimeErrorCode("RESULT_CONFLICT")
        evidence = frame["evidence"]
    if evidence != [receipt]:
        raise RuntimeErrorCode("RESULT_DIGEST_MISMATCH")
    return receipt


async def confirm_managed_result(store, run, a, provider, snapshot, *, frame, verifier, recover=False):
    """Only the trusted reconciler passes recover=True. Never renew an expired execution."""
    current = await store.get(run["id"])
    original = next((item for item in current["attempts"] if item["id"] == current["attempt_id"]), None)
    if (not original or any(a[k] != original[k] for k in
            ("id", "run_id", "worker_id", "worker_instance", "epoch", "authorization_epoch", "process_instance", "session_id"))
            or runtime_handle(a) != runtime_handle(original)):
        raise RuntimeErrorCode("STALE_OWNER")
    receipt = validate_snapshot(current, original, snapshot, frame)
    proof = dict(managed_receipt=receipt, managed_digest=digest(frame))
    if current["state"] == "succeeded":
        return replay(original, proof)
    await authorize_work(store, current, original, "accept_result", session_id=a["session_id"], verifier=verifier)
    blob = await asyncio.to_thread(provider.put, [encoded(frame)])
    return await store.complete(run["id"], a["id"], a["worker_id"], a["worker_instance"], a["epoch"],
        provider, blob.key, JsonlBridge.validate, managed=proof, recovery_version=run["version"] if recover else None)


def replay(attempt, proof):
    remote = attempt["remote"]
    if not remote.get("managed_artifact_id") or any(remote.get(k) != v for k, v in proof.items()):
        raise RuntimeErrorCode("RESULT_CONFLICT")
    return remote["managed_artifact_id"]


async def finish_instance(store, adapter, attempt):
    handle = runtime_handle(attempt)
    stopped = await adapter.stop(handle)
    if (stopped.handle != handle or stopped.process_instance != attempt["process_instance"]
            or stopped.alive or stopped.state not in {"exited", "dead"}):
        raise RuntimeErrorCode("PROCESS_EXIT_NOT_CONFIRMED")
    await adapter.remove(handle)
