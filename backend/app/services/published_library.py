"""Read a published generation within the existing E2AG Run scope."""
import json
import os
from pathlib import Path

import httpx

from app.runtime.database import RuntimeErrorCode
from .knowledge_index import require


async def published(provider, ref, args=None):
    p = provider.console.principal
    try:
        path = Path(os.environ["DIOS_LIBRARY_READER"])
        require(p and not path.is_symlink() and path.stat().st_uid == os.getuid()
                and not path.stat().st_mode & 0o077)
        grant = json.loads(path.read_text())
        require((provider.scope, p["issuer"], p["id"]) ==
                (grant["scope"], grant["issuer"], grant["principal"]))
        url = httpx.URL(grant["endpoint"])
        require(url.scheme == "https" or url.scheme == "http" and url.host in ("127.0.0.1", "::1"))
        obj = ref["object_ref"]
        require(obj["kind"] == "file")
        value = await provider.reader.get(obj)
        await provider.reader.authorize(value, "object.download")
        request = dict(op="check", id=ref["source_id"].removeprefix("library:"),
                       revision=ref["source_revision"], generation=ref["generation_id"])
        if args is not None:
            request.update(op="search", query=args["query"], limit=args["passages_per_source"])
        async with httpx.AsyncClient(trust_env=False, timeout=8) as client:
            response = await client.post(url, json=request, headers={"Authorization": "Bearer " + grant["token"]})
            require(response.status_code == 200)
            doc = response.json()
        require(doc["id"] == request["id"] and doc["revision"] == request["revision"]
                and doc["generation"] == request["generation"] and doc["state"] == "ready"
                and value["descriptor"]["digest"] == "sha256:" + doc["digest"])
        if args is not None:
            _, text = await provider.content(obj)
            require(len(doc["passages"]) <= request["limit"])
            for hit in doc["passages"]:
                pos = hit["selector"]
                require(pos["type"] == "TextPositionSelector" and 0 <= pos["start"] < pos["end"] <= len(text)
                        and text[pos["start"]:pos["end"]] == hit["text"])
            return dict(**ref, descriptor=value["descriptor"], snapshot_id=value["descriptor"]["digest"],
                        provenance=dict(namespace=doc["collection"], key=doc["id"],
                                        version=str(doc["revision"]), locator=doc["name"]),
                        passages=doc["passages"])
    except (httpx.HTTPError, KeyError, ValueError, TypeError, OSError) as exc:
        raise RuntimeErrorCode("KNOWLEDGE_INDEX_UNAVAILABLE") from exc
