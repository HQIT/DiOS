"""Managed adapter 0.2 requirements for immutable execution profiles."""

import re

from .package_lock import NAME, fail
from .store import encoded

VERSION = "0.2"
_NO_INPUT = object()
CAPABILITIES = {
    "task-events-v1", "task-result-v2", "tool-interception",
    "isolated-context", "confirmed-cancellation", "resident-jsonl-v1", "resident-tools-v1", "model-socket-v1",
}


def validate(adapter, capabilities):
    """Validate the declaration covered by the package digest and review."""
    if not isinstance(adapter, dict) or set(adapter) != {
        "contract_version", "id", "version", "harness", "harness_version",
        "transport", "max_input_bytes",
    }:
        fail("ADAPTER_DECLARATION_INVALID")
    if adapter["contract_version"] != VERSION:
        fail("ADAPTER_VERSION_UNSUPPORTED")
    for key in ("id", "harness"):
        if not isinstance(adapter[key], str) or not NAME.fullmatch(adapter[key]):
            fail("ADAPTER_DECLARATION_INVALID")
    for key in ("version", "harness_version"):
        if not isinstance(adapter[key], str) or not re.fullmatch(
            r"[0-9][A-Za-z0-9.+_-]{0,79}", adapter[key]
        ):
            fail("ADAPTER_DECLARATION_INVALID")
    limit = adapter["max_input_bytes"]
    if limit is not None and (type(limit) is not int or limit < 1):
        fail("ADAPTER_INPUT_LIMIT_INVALID")
    if adapter["transport"] not in ("task-files", "jsonl-v1", "service-http-v1"):
        fail("ADAPTER_TRANSPORT_UNSUPPORTED")
    if not set(capabilities) <= CAPABILITIES:
        fail("ADAPTER_CAPABILITY_UNKNOWN")
    if adapter["transport"] == "service-http-v1" and any(c.startswith(("task-", "resident-")) for c in capabilities):
        fail("ADAPTER_CAPABILITY_UNKNOWN")
    return adapter


def require_adapter(raw, lock, *, payload=_NO_INPUT):
    """Match one reviewed root, never the union of dependency capabilities."""
    packages = [
        row["manifest"] for row in (lock["packages"] if lock else [])
        if "adapter" in row["manifest"].get("declaration", {})
    ]
    if not packages and "agent_adapter" not in raw and "instance_policy" not in raw:
        return
    request = raw.get("agent_adapter")
    if (
        len(packages) != 1
        or not isinstance(request, dict)
        or set(request) != {"agent_ref", "package", "contract_version", "requires"}
        or not isinstance(request["agent_ref"], str)
        or not NAME.fullmatch(request["agent_ref"])
        or not isinstance(raw.get("governance"), dict)
        or raw["governance"].get("mode") != "e2ag"
    ):
        fail("ADAPTER_BINDING_INVALID")
    package = packages[0]
    if (
        package["kind"] != "harness"
        or package["name"] != request["package"]
        or not any(root["name"] == package["name"] for root in lock["roots"])
    ):
        fail("ADAPTER_BINDING_INVALID")
    declaration = package["declaration"]
    adapter = declaration["adapter"]
    if request["contract_version"] != adapter["contract_version"]:
        fail("ADAPTER_VERSION_UNSUPPORTED")
    if adapter["transport"] != raw.get("bridge"):
        fail("ADAPTER_TRANSPORT_UNSUPPORTED")
    if adapter["max_input_bytes"] is None:
        fail("ADAPTER_INPUT_LIMIT_INVALID")
    required = request["requires"]
    if (
        not isinstance(required, list)
        or any(not isinstance(c, str) for c in required)
        or len(set(required)) != len(required)
    ):
        fail("ADAPTER_REQUIREMENTS_INVALID")
    # Native tools must remain controllable even when no tools are granted.
    baseline = {"confirmed-cancellation", "isolated-context", "tool-interception"}
    if not baseline.union(required) <= set(declaration["capabilities"]):
        fail("ADAPTER_CAPABILITY_MISSING")
    resident_tools = "resident-tools-v1" in required
    channel = raw.get("tool_channel")
    if ("model-socket-v1" in required) != ("model_channel" in raw):
        fail("ADAPTER_BINDING_INVALID")
    if resident_tools and ("resident-jsonl-v1" not in required or not isinstance(channel, dict)
                           or set(channel) != {"tools"}):
        fail("ADAPTER_INSTANCE_POLICY_INVALID")
    if "resident-jsonl-v1" in required and (
        "instance_policy" not in raw or (channel is not None and not resident_tools)
        or not isinstance(raw.get("launch"), dict) or raw["launch"].get("mounts")
        or raw["launch"].get("command") != ["--resident"]
    ):
        fail("ADAPTER_INSTANCE_POLICY_INVALID")
    if "instance_policy" in raw:
        policy = raw["instance_policy"]
        if not isinstance(policy, dict) or "task-result-v2" not in required or not (
            policy == {"mode": "resident"} or (
                set(policy) == {"mode", "idle_seconds"} and policy["mode"] == "warm"
                and type(policy["idle_seconds"]) is int and policy["idle_seconds"] > 0
            )
        ):
            fail("ADAPTER_INSTANCE_POLICY_INVALID")
    if payload is not _NO_INPUT and len(encoded(payload)) > adapter["max_input_bytes"]:
        fail("ADAPTER_INPUT_TOO_LARGE")
