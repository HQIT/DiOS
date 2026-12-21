"""AG-UI message and terminal events scoped to a single run."""

from uuid import uuid4

from ag_ui import core


class RunEvents:
    def __init__(self, run: core.RunAgentInput):
        self.run = run
        self.message_id = None
        self.has_answer = False
        self.started = False
        self.closed = False

    def start(self) -> list[core.BaseEvent]:
        if self.started or self.closed:
            return []
        self.started = True
        return [core.RunStartedEvent(thread_id=self.run.thread_id, run_id=self.run.run_id)]

    def text(self, delta: str) -> list[core.BaseEvent]:
        events = []
        if self.message_id is None:
            self.message_id = uuid4().hex
            events.append(core.TextMessageStartEvent(message_id=self.message_id, role="assistant"))
        if delta.strip():
            self.has_answer = True
        events.append(core.TextMessageContentEvent(message_id=self.message_id, delta=delta))
        return events

    def end_text(self) -> list[core.BaseEvent]:
        if self.message_id is None:
            return []
        message_id, self.message_id = self.message_id, None
        return [core.TextMessageEndEvent(message_id=message_id)]

    def close(self, error: str | None = None) -> list[core.BaseEvent]:
        if self.closed:
            return []
        self.closed = True
        events = self.end_text()
        if error or not self.has_answer:
            events.append(
                core.RunErrorEvent(code=error or "EMPTY_RESPONSE", message="Service run incomplete")
            )
        else:
            events.append(
                core.RunFinishedEvent(thread_id=self.run.thread_id, run_id=self.run.run_id)
            )
        return events
