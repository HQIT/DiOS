"""Map DiAgent's Chat extensions to AG-UI events. The caller owns HTTP and persistence."""

import json
from uuid import uuid4

from ag_ui import core

from .events import RunEvents
from .protocol import ServiceConfig, read_run


class DeepAgentsTurn:
    path = "/v1/chat/completions"

    def __init__(self, body: dict, config: ServiceConfig):
        if not config.model.strip():
            raise ValueError("Missing Service model")
        self.config = config
        self.events = RunEvents(read_run(body))
        self.pending: dict[str, str] = {}
        self.seen: set[str] = set()
        self.stopped = False

    def request(self) -> dict:
        # The application already supplied history. No image-side session replay.
        return {
            "model": self.config.model,
            "messages": [
                {"role": msg.role, "content": msg.content} for msg in self.events.run.messages
            ],
            "stream": True,
            "tool_selection": {"tool_ids": list(self.config.tools)},
        }

    def start(self) -> list[core.BaseEvent]:
        return self.events.start()

    def feed(self, event: str, data: str) -> list[core.BaseEvent]:
        """Consume a complete SSE frame, never a partial network chunk."""
        if self.events.closed:
            return []
        if event in ("", "message") and data.strip() == "[DONE]":
            if self.stopped and not self.pending:
                return self.events.close()
            return self.finish()
        try:
            frame = json.loads(data)
            if self.stopped or not isinstance(frame, dict):
                raise ValueError
            if event == "tool_call":
                return self._tool(frame)
            if "error" in frame or event not in ("", "message"):
                raise ValueError
            (choice,) = frame["choices"]
            reason = choice.get("finish_reason")
            if reason not in (None, "stop"):
                raise ValueError
            self.stopped = reason == "stop"
            # Never copy reasoning_content or the original payload to the application.
            delta = choice["delta"].get("content")
            if delta is None or delta == "":
                return []
            if not isinstance(delta, str):
                raise TypeError
            return self.events.text(delta)
        except (AttributeError, KeyError, TypeError, ValueError):
            return self.events.close("INVALID_SERVICE_EVENT")

    def _tool(self, frame: dict) -> list[core.BaseEvent]:
        kind, key, name = frame["type"], frame["tool_call_id"], frame["tool_name"]
        if not isinstance(key, str) or not key.strip() or name not in self.config.tools:
            raise ValueError
        if "error" in frame and kind != "tool_call_error":
            raise ValueError
        if kind == "tool_call_start":
            if key in self.seen or not isinstance(frame["arguments"], dict):
                raise ValueError
            self.events.has_answer = False
            self.seen.add(key)
            self.pending[key] = name
            args = json.dumps(frame["arguments"], ensure_ascii=False, allow_nan=False)
            # AG-UI ends the argument stream here. DiAgent's tool_call_end carries the result later.
            return self.events.end_text() + [
                core.ToolCallStartEvent(tool_call_id=key, tool_call_name=name),
                core.ToolCallArgsEvent(tool_call_id=key, delta=args),
                core.ToolCallEndEvent(tool_call_id=key),
            ]
        if self.pending.pop(key, None) != name:
            raise ValueError
        if kind == "tool_call_error":
            return self.events.close("SERVICE_TOOL_ERROR")
        if kind != "tool_call_end" or not isinstance(frame["result"], str):
            raise ValueError
        # DiAgent reports at most 500 characters. Never expose approval tokens.
        result = frame["result"]
        if "pending_hil" in result:
            return self.events.close("APPROVAL_REQUIRED")
        return [
            core.ToolCallResultEvent(
                message_id=uuid4().hex, tool_call_id=key, role="tool", content=result
            )
        ]

    def finish(self) -> list[core.BaseEvent]:
        """EOF or transport failure before the native stop + DONE pair."""
        return self.events.close("SERVICE_STREAM_INTERRUPTED")
