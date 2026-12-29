"""Local FilePrincipals maintenance. No client-facing issuance endpoint."""
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import secrets
import stat
import time

from .database import RuntimeErrorCode
from .principal_updates import locked_catalog, publish, stage, stage_private
from .principals import FilePrincipals


def _private_digest(path):
    parent = path.parent.stat()
    if path.resolve(strict=True) != path or parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise RuntimeErrorCode("PRIVATE_FILE_REQUIRED")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > 1024):
            raise RuntimeErrorCode("PRIVATE_FILE_REQUIRED")
        return hashlib.sha256(stream.read(1024).strip()).hexdigest()


def rotate(catalog, token_file, *, issuer, scope, principal, revision, ttl, renew_before,
           replace_expired=False):
    if not 0 < 2 * renew_before < ttl:
        raise RuntimeErrorCode("INVALID_ROTATION_WINDOW")
    target = Path(token_file)
    with locked_catalog(catalog) as path:
        provider = FilePrincipals(path)
        document = provider.document()
        row = document["principals"].get(principal)
        now = time.time()
        if (document["issuer"] != issuer or not row or row["scope"] != scope
                or not row["enabled"] or row["expires_at"] <= now or row.get("principal_management")
                or "purpose" in row or provider.sources(document, row)):
            raise RuntimeErrorCode("AUTH_ACTION_DENIED")
        if row["revision"] != revision:
            raise RuntimeErrorCode("VERSION_CONFLICT")
        digest = _private_digest(target)
        old = next((t for t in row["tokens"] if secrets.compare_digest(t["sha256"], digest)), None)
        if (not old or not old["enabled"] or old["not_before"] > now
                or (old["expires_at"] <= now and not replace_expired)):
            raise RuntimeErrorCode("AUTH_ACTION_DENIED")
        expires = min(now + ttl, row["expires_at"])
        result = dict(principal_id=principal, revision=revision, rotated=False,
                      expires_at=min(old["expires_at"], row["expires_at"]),
                      principal_expires_at=row["expires_at"])
        if old["expires_at"] > now + renew_before or old["expires_at"] >= expires:
            return result

        # Existing readers keep their original deadline. Never extend the old secret.
        live = [t for t in row["tokens"] if t["expires_at"] > now]
        if len(live) >= 8:
            raise RuntimeErrorCode("TOKEN_SLOTS_FULL")
        secret = secrets.token_urlsafe(32).encode("ascii")
        new = dict(sha256=hashlib.sha256(secret).hexdigest(), enabled=True,
                   not_before=now, expires_at=expires)
        replacement = dict(row, tokens=[*live, new])
        updated = dict(document, principals={**document["principals"], principal: replacement})
        with ExitStack() as cleanup:
            def track(file):
                cleanup.callback(file.unlink, missing_ok=True)
                return file

            staged = track(stage(path, updated))
            private = track(stage_private(target, secret))
            if provider.document() != document or _private_digest(target) != digest:
                raise RuntimeErrorCode("VERSION_CONFLICT")
            # Register first. A crash between renames leaves the old deadline intact.
            try:
                publish(staged, path)
                publish(private, target)
            except OSError:
                # A failed fsync after the secret rename must not invalidate it.
                if private.exists() and provider.document() == updated:
                    publish(track(stage(path, document)), path)
                raise
        return dict(result, rotated=True, expires_at=expires)
