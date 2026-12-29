"""Trusted rotation uses the same authority as the existing FilePrincipals API."""
import asyncio
import json
import sys
import time
import unittest
from unittest.mock import patch

from app.runtime.database import RuntimeErrorCode
from app.runtime.principal_rotation import rotate
from app.runtime.principal_updates import locked_catalog, publish
from app.runtime.principals import FilePrincipals
import test_runtime_principals as fixtures


class RotationTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixtures.PrincipalTests.asyncTearDown
    save = fixtures.PrincipalTests.save
    submit_as = fixtures.PrincipalTests.submit_as
    headers_for = fixtures.PrincipalTests.headers_for
    finish = fixtures.PrincipalTests.finish

    async def asyncSetUp(self):
        await fixtures.PrincipalTests.asyncSetUp(self)
        self.target = self.root / "principal.token"
        self.target.write_text(self.tokens["a"])
        self.target.chmod(0o600)
        self.row = self.directory["principals"]["a"]
        self.now = time.time()
        self.row["tokens"][0]["expires_at"] = self.now + 60
        self.save()

    def rotate(self, **options):
        args = dict(issuer=self.directory["issuer"], scope="one", principal="a",
                    revision=1, ttl=3600, renew_before=300)
        return rotate(self.identities, self.target, **{**args, **options})

    async def test_dedicated_rotation_cannot_reissue(self):
        for purpose in ("operator", "application"):
            fixtures.dedicated(self.row, purpose)
            for expired in (False, True):
                self.row["tokens"][0]["expires_at"] = self.now + (-1 if expired else 60)
                self.save()
                before = self.identities.read_bytes()
                with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
                    self.rotate(replace_expired=expired)
                self.assertEqual(self.identities.read_bytes(), before)
                self.assertEqual(self.target.read_text(), self.tokens["a"])

    async def test_cli_rotation_preserves_inflight_work_and_retires_old_secret(self):
        run = await self.submit_as("a")
        old = self.tokens["a"]
        command = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.runtime.cli", "--scope", "one", "identity-rotate-token",
            "--catalog", str(self.identities), "--token-file", str(self.target),
            "--issuer", self.directory["issuer"], "--principal", "a", "--revision", "1",
            "--ttl", "3600", "--renew-before", "300", stdout=asyncio.subprocess.PIPE)
        stdout, _ = await command.communicate()
        self.assertEqual(command.returncode, 0)
        self.assertTrue(json.loads(stdout)["rotated"])
        new = self.tokens["a"] = self.target.read_text()
        self.assertNotEqual(old, new)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)
        for value in (old, new, "sha256"):
            self.assertNotIn(value, stdout.decode())
        self.assertFalse(self.rotate()["rotated"])
        provider = FilePrincipals(self.identities)
        self.assertEqual(provider.authenticate(old, "one"), provider.authenticate(new, "one"))
        with patch("time.time", return_value=self.now + 61):
            with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
                provider.authenticate(old, "one")
            self.assertEqual(provider.authenticate(new, "one")["revision"], 1)
        self.assertEqual((await self.submit_as("a"))["id"], run["id"])
        await self.finish()

    async def test_missed_window_needs_explicit_reissue_and_respects_grant(self):
        self.row["tokens"][0]["expires_at"] = self.now - 1
        self.row["expires_at"] = self.now + 100
        self.save()
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_ACTION_DENIED"):
            self.rotate()
        result = self.rotate(replace_expired=True)
        self.assertEqual(result["expires_at"], self.row["expires_at"])
        self.assertFalse(self.rotate()["rotated"])
        with self.assertRaisesRegex(RuntimeErrorCode, "AUTH_UNAUTHENTICATED"):
            FilePrincipals(self.identities).authenticate(self.tokens["a"], "one")

    async def test_invalid_authority_and_unsafe_target_do_not_write(self):
        for args in [dict(issuer="other"), dict(scope="other"), dict(principal="b"),
                     dict(revision=2), dict(ttl=300)]:
            with self.assertRaises(RuntimeErrorCode):
                self.rotate(**args)
        with locked_catalog(self.identities), self.assertRaisesRegex(RuntimeErrorCode, "IDENTITY_UPDATE_BUSY"):
            self.rotate()
        self.target.chmod(0o644)
        with self.assertRaisesRegex(RuntimeErrorCode, "PRIVATE_FILE_REQUIRED"):
            self.rotate()
        self.target.chmod(0o600)
        self.assertEqual(FilePrincipals(self.identities).document(), self.directory)
        for obj, field, value in [(self.row, "enabled", False), (self.row, "expires_at", self.now - 1),
                                  (self.row["tokens"][0], "enabled", False)]:
            original = obj[field]
            obj[field] = value
            self.save()
            with self.assertRaises(RuntimeErrorCode):
                self.rotate(replace_expired=True)
            self.assertEqual(FilePrincipals(self.identities).document(), self.directory)
            obj[field] = original
        self.assertEqual(self.target.read_text(), self.tokens["a"])

    async def test_recover_before_or_after_secret_rename(self):
        def fail(file, target):
            if target != self.target or after_rename:
                publish(file, target)
            if target == self.target:
                raise OSError()

        for after_rename in (False, True):
            with patch("app.runtime.principal_rotation.publish", fail), self.assertRaises(OSError):
                self.rotate()
            provider = FilePrincipals(self.identities)
            self.assertEqual(provider.authenticate(self.target.read_text(), "one")["id"], "a")
            self.assertEqual(provider.document() == self.directory, not after_rename)
        self.assertFalse(self.rotate()["rotated"])
