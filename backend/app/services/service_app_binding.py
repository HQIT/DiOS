"""Deployment-owned application admission. No user authority or execution grant."""

import asyncio
import re
import secrets

from sqlalchemy import select

from app.config import settings
from app.models.tables import Agent
from app.runtime.database import RuntimeErrorCode
from app.runtime.principals import FilePrincipals
from app.runtime.store import identifier
from app.runtime.work_policy import FileWorkPolicy
from app.services.e2ag import evaluate_work_permission


class _ApplicationPrincipals(FilePrincipals):
    """Keep unknown or rotated backend tokens out of OAuth introspection."""

    def document(self):
        doc = super().document()
        doc.pop("oauth_intake", None)
        doc["principals"] = {
            key: row for key, row in doc["principals"].items()
            if "upstream" not in row and "source_refs" not in row
        }
        return doc


def _service_permission(permission):
    return permission["action"] == "service.connect" and permission["resource_kind"] == "agent_service"


def _service_grant(row, service):
    # Tokens authenticate the whole principal, even when only one target is requested.
    if row.get("objects") or row.get("principal_management") or row.get("object_publication"):
        raise RuntimeErrorCode("AUTH_ACTION_DENIED")
    for grant in row["profiles"].values():
        if grant["actions"] or not all(map(_service_permission, grant["permissions"])):
            raise RuntimeErrorCode("AUTH_ACTION_DENIED")
    return row["profiles"].get(service)


def _binding(token, service):
    if (
        not isinstance(token, str)
        or not 1 <= len(token) <= 16384
        or not token.isascii()
        or secrets.compare_digest(token.encode(), settings.access_token.encode())
    ):
        raise RuntimeErrorCode("AUTH_UNAUTHENTICATED")
    try:
        # Resolve the catalog and service from one deployment policy snapshot.
        config = FileWorkPolicy(settings.runtime_policy_file).configuration()
        if (
            set(config) != {"version", "policy_id", "subject", "actor", "profiles", "identity_catalog"}
            or type(config["version"]) is not int
            or config["version"] != 1
        ):
            raise RuntimeErrorCode("AUTH_PROVIDER_UNAVAILABLE")
        for key in ("policy_id", "subject", "actor"):
            identifier(config[key])
        provider = _ApplicationPrincipals(config["identity_catalog"])
        principal = provider.authenticate(token, settings.runtime_scope)
        grant = _service_grant(provider.current(principal), service)
        profile = config["profiles"].get(service)
        if not grant or not profile or set(profile) != {"profile_digest", "permissions"}:
            raise RuntimeErrorCode("AUTH_ACTION_DENIED")

        # Only the deployment can select an Agent. Never choose among alternatives
        # using the caller's permissions, or accept an Agent ID from the request.
        layers = profile["permissions"]
        targets = [row for row in layers["service"] if _service_permission(row)]
        if len(targets) != 1:
            raise RuntimeErrorCode("AUTH_ACTION_DENIED")
        target = targets[0]
        if (
            not re.fullmatch("[a-f0-9]{64}", profile["profile_digest"])
            or target["resource_version"] != profile["profile_digest"]
            or target["constraint_revision"] != config["policy_id"]
            or target not in grant["permissions"]
            or not evaluate_work_permission(layers, target).permits_execution
        ):
            raise RuntimeErrorCode("AUTH_ACTION_DENIED")
        return dict(
            issuer=principal["issuer"],
            scope=principal["scope"],
            application_id=principal["id"],
            revision=principal["revision"],
            service=service,
            agent_id=target["resource_id"],
            profile_digest=profile["profile_digest"],
            policy_id=config["policy_id"],
        )
    except RuntimeErrorCode:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise RuntimeErrorCode("AUTH_PROVIDER_UNAVAILABLE") from None


async def authorize_application(db, token: str, service: str) -> dict:
    """Resolve a server-side service on each admission, before checking delegation."""
    binding = await asyncio.to_thread(_binding, token, service)
    agent_id = await db.scalar(
        select(Agent.id).where(Agent.id == binding["agent_id"], Agent.mode == "service")
    )
    if agent_id != binding["agent_id"]:
        raise RuntimeErrorCode("AUTH_ACTION_DENIED")
    return binding
