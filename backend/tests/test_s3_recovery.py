"""Local maintenance for databases that also reference S3 file versions."""
import asyncio
from types import SimpleNamespace
import unittest

from app.runtime.artifacts import LocalArtifacts
from app.runtime.database import Database, RuntimeErrorCode
from app.runtime.object_collection import collect
from app.runtime.recovery import backup_sqlite, restore_sqlite
from app.services.object_access import ObjectReader
import test_runtime_object_collection as fixtures
from test_s3_files import MemoryS3, S3Artifacts, S3_AVAILABLE


@unittest.skipUnless(S3_AVAILABLE, "install requirements-s3.txt for S3 tests")
class MixedStorage(unittest.IsolatedAsyncioTestCase):
    postgres = False
    asyncSetUp = fixtures.CollectionTests.asyncSetUp
    asyncTearDown = fixtures.CollectionTests.asyncTearDown
    offline = fixtures.CollectionTests.offline
    publish = fixtures.CollectionTests.publish
    delete = fixtures.CollectionTests.delete

    async def test_local_collection_and_mixed_restore(self):
        local = await self.publish("local", b"keep")
        duplicate = await self.publish("duplicate", b"shared")
        remote = S3Artifacts({"bucket": "test"}, client=MemoryS3())
        external = await self.catalog.publish(remote, [b"shared"], "remote", "operator")
        self.assertEqual(duplicate["storage"]["key"], external["storage"]["key"])
        await self.delete(duplicate, "remove-local")
        await self.offline()
        root = self.root / "objects"
        report = collect(self.url, root, apply=True, key="gc")
        self.assertEqual(report["collected_blobs"], 1)
        self.assertFalse((root / external["storage"]["key"]).exists())

        bundle, target = self.root / "backup", self.root / "restored"
        manifest = await asyncio.to_thread(backup_sqlite, self.url, root, bundle)
        self.assertEqual(set(manifest["objects"]), {local["storage"]["key"]})
        needs = manifest["inventory"]["external"]
        self.assertEqual([(n["scope"], n["reference"]) for n in needs
                          if n["kind"] == "file-storage"], [(self.scope, remote.name)])
        await restore_sqlite(bundle, target)
        db = Database("sqlite+aiosqlite:///" + str(target / "state.sqlite"))
        files = LocalArtifacts(target / "objects")
        self.addAsyncCleanup(db.close)
        self.addCleanup(files.close)
        console = SimpleNamespace(db=db, scope=self.scope, principal=None, provider=files)
        reader = ObjectReader(console)
        with self.assertRaisesRegex(RuntimeErrorCode, "ARTIFACT_PROVIDER_UNAVAILABLE"):
            await reader.prepare(external["ref"])
        console.file_provider = remote
        for value, expected in [(local, b"keep"), (external, b"shared")]:
            current = await reader.get(value["ref"])
            self.assertEqual(b"".join([part async for part in reader.stream(current)]), expected)

    async def test_unrecognized_provider_blocks_maintenance(self):
        await self.publish("local")
        unknown = S3Artifacts({"bucket": "test"}, client=MemoryS3())
        unknown.name = "s3-files-v1:invalid"
        await self.catalog.publish(unknown, [b"content"], "unknown", "operator")
        await self.offline()
        root = self.root / "objects"
        with self.assertRaisesRegex(RuntimeErrorCode, "BACKUP_ARTIFACT_PROVIDER_UNSUPPORTED"):
            await asyncio.to_thread(backup_sqlite, self.url, root, self.root / "backup")
        with self.assertRaisesRegex(RuntimeErrorCode, "BACKUP_ARTIFACT_PROVIDER_UNSUPPORTED"):
            collect(self.url, root)
