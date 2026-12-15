"""Loopback-only AG-UI wire example. Fixed synthetic input, no execution authority."""

import asyncio
from pathlib import Path

from ag_ui.core import Event, RunAgentInput
from ag_ui.encoder import EventEncoder
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import TypeAdapter, ValidationError

ROOT = Path(__file__).resolve().parent


def create(*, failure=False):
    expected = RunAgentInput.model_validate_json((ROOT / "service.json").read_bytes())
    name = "service_error.events.json" if failure else "service.events.json"
    events = TypeAdapter(list[Event]).validate_json((ROOT / name).read_bytes())
    encoder = EventEncoder()
    app = FastAPI()

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.post("/v1/runs")
    async def run(request: Request):
        try:
            supplied = RunAgentInput.model_validate_json(await request.body())
        except ValidationError:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        if supplied != expected:
            return JSONResponse({"error": "invalid_request"}, status_code=400)

        async def stream():
            for event in events:
                yield encoder.encode(event)
                await asyncio.sleep(0)

        return StreamingResponse(stream(), media_type=encoder.get_content_type())

    return app


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(create(), host="127.0.0.1", port=8000)
