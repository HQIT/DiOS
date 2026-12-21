"""AG-UI describes one application turn. Each Service adapter maps its native protocol.

Only the platform supplies the model and tool grants.
"""

from dataclasses import dataclass
from typing import Protocol

from ag_ui.core import BaseEvent, RunAgentInput


@dataclass(frozen=True)
class ServiceConfig:
    model: str
    tools: tuple[str, ...] = ()


class ServiceTurn(Protocol):
    path: str

    def request(self) -> dict: ...
    def start(self) -> list[BaseEvent]: ...
    def feed(self, event: str, data: str) -> list[BaseEvent]: ...
    def finish(self) -> list[BaseEvent]: ...


def read_run(body: dict) -> RunAgentInput:
    """The first adapter accepts text history, not client-supplied execution policy."""
    run = RunAgentInput.model_validate(body)
    if (
        not run.thread_id.strip()
        or not run.run_id.strip()
        or run.model_extra
        or run.tools
        or run.forwarded_props
        or run.state
        or run.context
        or run.resume
        or run.parent_run_id
        or not run.messages
        or run.messages[-1].role != "user"
    ):
        raise ValueError("Unsupported Service run")
    seen = set()
    for msg in run.messages:
        if (
            msg.role not in {"user", "assistant"}
            or not msg.id.strip()
            or msg.id in seen
            or msg.model_extra
            or getattr(msg, "tool_calls", None)
            or not isinstance(msg.content, str)
            or not msg.content.strip()
        ):
            raise ValueError("Expected text messages with distinct IDs")
        seen.add(msg.id)
    return run
