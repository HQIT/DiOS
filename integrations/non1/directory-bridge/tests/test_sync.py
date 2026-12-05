import asyncio
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import unquote, urlsplit

from dios_directory.journal import Journal
from dios_directory.scim import ScimClient, SyncError
from dios_directory.sync import sync_once
from test_mapping import fixture


class DirectoryServer:
    def __init__(self, snapshot):
        self.resources = {kind + "/" + row["id"]: copy.deepcopy(row)
                          for kind, section in (("Users", "users"), ("Groups", "groups"))
                          for row in snapshot[section]["Resources"]}
        self.calls, self.not_modified, self.status, self.headers = [], 0, 200, {}
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                key = unquote(urlsplit(self.path).path).removeprefix("/scim/")
                state.calls.append(key)
                if self.headers.get("Authorization") != "Bearer fixture-token":
                    self.send_response(401); self.end_headers(); return
                if state.status != 200:
                    self.send_response(state.status)
                    for k, v in state.headers.items(): self.send_header(k, v)
                    self.end_headers(); return
                if key not in state.resources:
                    self.send_response(404); self.send_header("Content-Type", "application/scim+json"); self.end_headers()
                    self.wfile.write(json.dumps({"schemas": ["urn:ietf:params:scim:api:messages:2.0:Error"], "status": "404"}).encode()); return
                value = state.resources[key]
                raw = json.dumps(value, sort_keys=True).encode()
                import hashlib
                etag = '"' + hashlib.sha256(raw).hexdigest() + '"'
                if self.headers.get("If-None-Match") == etag:
                    state.not_modified += 1
                    self.send_response(304); self.send_header("ETag", etag); self.end_headers(); return
                self.send_response(200); self.send_header("Content-Type", "application/scim+json")
                self.send_header("ETag", etag); self.send_header("Content-Length", str(len(raw))); self.end_headers()
                self.wfile.write(raw)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/scim"

    def close(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(2)


class Runtime:
    def __init__(self, rows):
        self.rows = {r["principal_id"]: copy.deepcopy(r) for r in rows}
        self.calls, self.fail, self.crash = [], False, False

    async def projection(self, pid): return copy.deepcopy(self.rows[pid])

    async def apply(self, patch):
        if self.fail: raise SyncError("RUNTIME_RESPONSE_UNCERTAIN")
        self.calls.append(copy.deepcopy(patch))
        row = self.rows[patch["principal_id"]]
        replay = row["revision"] == patch["expected_revision"] + 1 and all(row[k] == v for k,v in patch["changes"].items())
        if not replay:
            if row["revision"] != patch["expected_revision"]: raise SyncError("IDENTITY_VERSION_CONFLICT")
            row.update(copy.deepcopy(patch["changes"]), revision=patch["expected_revision"]+1)
        if self.crash:
            self.crash = False
            raise InterruptedError("simulated lost receipt")
        return {"principal_id": row["principal_id"], "revision": row["revision"],
                "enabled": row["enabled"], "already_published": replay}


class SyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        snapshot, self.mapping, current = fixture()
        self.server = DirectoryServer(snapshot)
        self.token = self.root / "token"; self.token.write_text("fixture-token"); self.token.chmod(0o600)
        self.config = {"base_url": self.server.url, "token_file": str(self.token), "runtime_command": [sys.executable],
                       "catalog": "/trusted/catalog", "missing_resources": "disable"}
        self.state, self.now = self.root / "state", 1000
        self.runtime = Runtime(current)

    async def asyncTearDown(self):
        await asyncio.to_thread(self.server.close); self.temp.cleanup()

    async def once(self):
        return await sync_once(self.config, self.mapping, self.state, runtime=self.runtime, clock=lambda: self.now)














if __name__ == "__main__": unittest.main()
