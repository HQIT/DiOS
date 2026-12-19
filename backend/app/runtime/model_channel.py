"""Attempt-scoped model transport beside the Worker tool socket."""
import asyncio
import json
import socket
import struct

import httpx
import uvicorn
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from uvicorn.protocols.http.h11_impl import H11Protocol
from uvicorn.server import ServerState

from .authorization import authorize_work
from .database import RuntimeErrorCode
from .worker_tool_channel import WorkerToolChannel


def validate_model_channel(raw):
    policy = raw["model_channel"]
    launch, tools = raw.get("launch"), raw.get("tool_channel")
    if (not isinstance(raw.get("secrets"), list) or any(not isinstance(r, dict) for r in raw["secrets"])
            or not isinstance(raw.get("agent_adapter"), dict) or raw.get("bridge") != "jsonl-v1" or not isinstance(launch, dict)
            or launch.get("network") != "none" or launch.get("mounts")
            or not isinstance(tools, dict) or set(tools) != {"tools"}
            or "model-socket-v1" not in raw.get("agent_adapter", {}).get("requires", [])
            or not isinstance(policy, dict) or set(policy) != {"model", "base_url", "credential_ref"}
            or any(not isinstance(v, str) or not v.strip() for v in policy.values())):
        raise RuntimeErrorCode("MODEL_CHANNEL_PROFILE_INVALID")
    try:
        url = httpx.URL(policy["base_url"])
    except httpx.InvalidURL:
        raise RuntimeErrorCode("MODEL_CHANNEL_PROFILE_INVALID") from None
    if (url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment
            or sum(r.get("ref") == policy["credential_ref"] for r in raw.get("secrets", [])) != 1):
        raise RuntimeErrorCode("MODEL_CHANNEL_PROFILE_INVALID")


class ModelToolChannel(WorkerToolChannel):
    def __init__(self, gate, binding, policy, uid, model, verifier):
        super().__init__(gate, binding, policy, uid)
        self.model, self.verifier = model, verifier
        self.http, self.state = None, ServerState()

    async def initialize(self):
        await super().initialize()
        run, _ = await self._owner()
        ref = self.model["credential_ref"]
        if not self.gate.secrets or any((r.get("credential_ref") or {}).get("ref") == ref
                                        for r in self.registered.values()):
            raise RuntimeErrorCode("SECRET_ACCESS_DENIED")
        self.credential, = [r for r in run["input"]["secret_refs"] if r["ref"] == ref]

    async def listen(self, **kwargs):
        mount = await super().listen(**kwargs)
        path = self.directory / "model.sock"
        config = uvicorn.Config(self.infer, interface="asgi3", loop="asyncio", http="h11", ws="none",
                                log_config=None, proxy_headers=False, access_log=False, timeout_keep_alive=0)
        config.load()

        class PeerProtocol(H11Protocol):
            def connection_made(protocol, transport):
                super().connection_made(transport)
                peer = transport.get_extra_info("socket")
                _, uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if self.closing or uid != self.uid or len(self.state.connections) > 8:
                    transport.abort()

        self.http = await asyncio.get_running_loop().create_unix_server(
            lambda: PeerProtocol(config=config, server_state=self.state, app_state={}), path=str(path))
        path.chmod(0o666)
        return mount

    async def close(self, *, keep_directory=False):
        self.closing = True
        if self.http:
            self.http.close()
            for protocol in list(self.state.connections):
                protocol.transport.abort()
            tasks = list(self.state.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.http.wait_closed()
            (self.directory / "model.sock").unlink(missing_ok=True)
            self.http = None
        await super().close(keep_directory=keep_directory)

    async def infer(self, scope, receive, send):
        async def reject(status):
            await Response(status_code=status)(scope, receive, send)

        if (self.closing or not self.session_id or scope["method"] != "POST"
                or scope["raw_path"] != b"/v1/chat/completions" or scope["query_string"]):
            return await reject(403)
        body = bytearray()
        try:
            async with asyncio.timeout(30):
                async for chunk in Request(scope, receive).stream():
                    if len(body) + len(chunk) > 16 * 1024 * 1024:
                        return await reject(413)
                    body.extend(chunk)
            payload = json.loads(body)
            if not isinstance(payload, dict) or payload.get("model") != self.model["model"]:
                return await reject(403)
            base = self.model["base_url"]
            run, _ = await self._owner()
            token = await asyncio.to_thread(self.gate.secrets.model_token, run["input"]["runtime_profile"],
                                            self.credential, base, payload["model"])
            run, attempt = await self._owner()
            await authorize_work(self.store, run, attempt, "execute", session_id=self.session_id, verifier=self.verifier)
        except Exception:
            return await reject(403)
        if self.closing:
            return await reject(403)
        started = False
        try:
            async with httpx.AsyncClient(timeout=90, trust_env=False) as client:
                async with client.stream("POST", base.rstrip("/") + "/chat/completions", json=payload,
                                         headers={"Authorization": "Bearer " + token}) as upstream:
                    if upstream.status_code != 200:
                        return await reject(502)
                    started = True
                    media = "text/event-stream" if payload.get("stream") else "application/json"
                    await StreamingResponse(upstream.aiter_bytes(), media_type=media)(scope, receive, send)
        except Exception:
            if started:
                raise RuntimeError("MODEL_STREAM_INTERRUPTED") from None
            return await reject(502)
