"""Only the host-side upstream is synthetic. Requests use the actual Unix listener."""
import hashlib
import json
import os
import socket
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.runtime.database import RuntimeErrorCode
from app.runtime.execution_revisions import compile_profile
from app.runtime.model_channel import ModelToolChannel
from app.runtime.package_lock import manifest
from app.runtime.secret_provider import FileSecretMounts
from test_adapter_admission import frozen, harness

REF = dict(ref="model", version="v1", target="/run/secrets/model")
MODEL = dict(credential_ref="model", model="fixture", base_url="https://model.invalid/v1")


class ModelAdmission(unittest.TestCase):
    def test_pinned_destination_and_no_direct_network_or_mounts(self):
        item = harness()
        item["declaration"]["capabilities"].append("model-socket-v1")
        raw = frozen(manifest(item))
        raw["agent_adapter"]["requires"].append("model-socket-v1")
        raw.update(model_channel=MODEL, secrets=[REF])
        raw["launch"].update(network="none", command=None)
        compile_profile(raw)
        for changed in (dict(secrets=[]), dict(launch=dict(raw["launch"], network="bridge")),
                        dict(model_channel=dict(MODEL,base_url="http://model.invalid")),
                        dict(tool_channel={"tools":{"lookup":"search"}, "worker_secret_refs":["model"]})):
            with self.assertRaisesRegex(RuntimeErrorCode, "MODEL_CHANNEL_PROFILE_INVALID"):
                compile_profile(dict(raw, **changed))


@unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "Linux Worker")
class ModelRequests(unittest.IsolatedAsyncioTestCase):
    async def test_each_request_uses_current_binding_and_checked_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalog, key = Path(tmp)/"catalog", Path(tmp)/"key"
            def rotate(value, **update):
                key.write_bytes(value)
                key.chmod(0o600)
                row = dict(state="active", scope="scope", profiles=["profile"], version="v1",
                           base_url=MODEL["base_url"], model="fixture", path=str(key),
                           sha256=hashlib.sha256(value).hexdigest())
                row.update(update)
                catalog.write_text(json.dumps(dict(version=1,secrets={"model":row})))
                catalog.chmod(0o600)

            gate = SimpleNamespace(store=SimpleNamespace(scope="scope"), secrets=FileSecretMounts(catalog,"scope"))
            verify = AsyncMock(return_value=True)
            channel = ModelToolChannel(gate, (), {"tools":{"lookup":"search"}}, os.getuid(), MODEL, verify)
            run = dict(id="run",input=dict(runtime_profile="profile",work_authorization_ref="grant"),
                       revoked=False,cancel_requested=False,authorization_epoch=1)
            attempt = dict(id="attempt",worker_id="w",worker_instance="i",epoch=1,authorization_epoch=1)
            channel._owner = AsyncMock(return_value=(run,attempt))
            channel.credential = REF
            await channel.listen()
            self.addAsyncCleanup(channel.close)
            path = channel.directory / "model.sock"
            seen = []
            def upstream(req):
                seen.append((str(req.url),req.headers["authorization"]))
                return httpx.Response(200,content=b"ok")
            upstream_client = httpx.AsyncClient
            async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(path))) as client:
                async def post(model="fixture"):
                    response = await client.post("http://local/v1/chat/completions", json={"model":model},
                                                 headers={"Authorization":"Bearer ignored"})
                    return response.status_code
                with patch("httpx.AsyncClient",side_effect=lambda **kw: upstream_client(
                        **kw,transport=httpx.MockTransport(upstream))):
                    rotate(b"one")
                    self.assertEqual(await post(),403)
                    channel.session_id = "session"
                    self.assertEqual(await post("other"),403)
                    self.assertEqual(await post(),200)
                    rotate(b"two")
                    self.assertEqual(await post(),200)
                    verify.return_value = False
                    self.assertEqual(await post(),403)
                    verify.return_value = True
                    for change in (dict(state="revoked"),dict(version="v2"),dict(base_url="https://other.invalid")):
                        rotate(b"three",**change)
                        self.assertEqual(await post(),403)
                    rotate(b"valid")
                    with self.assertRaisesRegex(RuntimeErrorCode,"SECRET_ACCESS_DENIED"):
                        gate.secrets.resolve("profile",[REF])
                    key.write_bytes(b"changed")
                    self.assertEqual(await post(),403)
            self.assertEqual(seen,[(MODEL["base_url"]+"/chat/completions","Bearer "+v) for v in ("one","two")])
            self.assertEqual(verify.await_count,3)
            await channel.close()
            self.assertFalse(path.exists())
