"""Exact publisher receipts and conservative reference checks for governed files."""

from sqlalchemy import String, and_, cast, or_, select

from .database import RuntimeErrorCode
from .knowledge_schema import require as require_knowledge, sources
from .object_access import ObjectPolicies
from .object_access_schema import require as require_policy
from .object_lifetime_schema import require as require_lifetime
from .object_schema import links, receipts, require
from .objects import Objects, public, reference
from .store import digest, identifier


def publication_binding(identity, key):
    identifier(key)
    return "publisher:" + digest(identity), "publish:" + digest([identity, key])


def matches(column, ref):
    # Text comparison also handles external links with nonnumeric versions.
    return and_(
        column["kind"].as_string() == ref["kind"],
        column["id"].as_string() == ref["id"],
        cast(column["version"].as_string(), String) == str(ref["version"]),
    )


async def inspect_publication(c, lifetime, identity, key):
    """Use the caller's scope snapshot or deletion transaction, never a cached preview."""
    db, scope = lifetime.db, lifetime.scope
    actor, stored_key = publication_binding(identity, key)
    await require(c)
    receipt = (await c.execute(select(receipts).where(
        receipts.c.scope == scope, receipts.c.key == stored_key
    ))).mappings().first()
    if not receipt or identity["scope"] != scope:
        raise RuntimeErrorCode("NOT_FOUND")
    ref = reference("file", receipt["object_id"], receipt["version"])
    value = await Objects(db, scope)._get(c, ref)
    if value["created_by"] != actor:
        raise RuntimeErrorCode("NOT_FOUND")

    await require_lifetime(c)
    await require_policy(c)
    await require_knowledge(c)
    policy = await ObjectPolicies(db, scope).row(c, ref)
    row = await lifetime.row(c, ref)
    now = await db.now(c)
    blockers = []
    if row and row["retain_until"] > now:
        blockers.append("retention")
    if not policy or any(g["principal"] != identity for g in policy["grants"]):
        blockers.append("other_grant")
    outgoing = and_(
        links.c.source_kind == "file", links.c.source_id == ref["id"],
        links.c.source_version == ref["version"],
    )
    if (await c.execute(select(links.c.id).where(
        links.c.scope == scope, or_(outgoing, matches(links.c.target, ref))
    ).limit(1))).first():
        blockers.append("relation")
    if (await c.execute(select(sources.c.id).where(
        sources.c.scope == scope, matches(sources.c.object_ref, ref)
    ).limit(1))).first():
        blockers.append("knowledge_source")
    return dict(public(value), lifecycle_revision=row["revision"] if row else 0,
                blockers=blockers)
