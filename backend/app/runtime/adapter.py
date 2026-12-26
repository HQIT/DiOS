"""Lifecycle contract. Protocol/session semantics belong to a separate bridge."""
from dataclasses import dataclass, field, asdict
import hashlib
import json
from pathlib import Path
from typing import Protocol
from .database import RuntimeErrorCode


@dataclass(frozen=True)
class Mount:
    source: str
    target: str
    read_only: bool = True


@dataclass(frozen=True)
class LaunchSpec:
    image: str
    command: tuple[str, ...] | None
    kind: str = 'task'
    environment: dict[str, str] = field(default_factory=dict)
    mounts: tuple[Mount, ...] = ()
    network: str = 'none'
    working_dir: str = '/tmp'
    user: str = '65534:65534'
    memory_bytes: int = 256 * 1024 * 1024
    cpu_count: float = 1.0
    pids_limit: int = 64
    read_only_root: bool = True
    host_aliases: dict[str, str] = field(default_factory=dict)

    def validate(self):
        if (not self.image or self.command == () or self.command == [] or self.kind not in {'task', 'service'}
                or (self.command is not None and not all(isinstance(s, str) and s for s in self.command))
                or not self.network or not self.user or not self.working_dir.startswith('/')
                or type(self.memory_bytes) is not int or self.memory_bytes < 16 * 1024 * 1024
                or not 0 < self.cpu_count <= 128 or not 1 <= self.pids_limit <= 4096):
            raise RuntimeErrorCode('INVALID_LAUNCH_SPEC')
        for mount in self.mounts:
            if not Path(mount.source).is_absolute() or not mount.target.startswith('/'):
                raise RuntimeErrorCode('INVALID_MOUNT')
        if len({m.target for m in self.mounts}) != len(self.mounts):
            raise RuntimeErrorCode('DUPLICATE_MOUNT')
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in self.environment.items()):
            raise RuntimeErrorCode('INVALID_ENVIRONMENT')
        if not all(isinstance(k, str) and k and isinstance(v, str) and v for k, v in self.host_aliases.items()):
            raise RuntimeErrorCode('INVALID_HOST_ALIASES')

    def fingerprint(self):
        self.validate()
        values = asdict(self)
        if not self.host_aliases:
            values.pop('host_aliases')  # Preserve already persisted profile digests.
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Observation:
    handle: str
    state: str
    alive: bool
    pid: int | None
    process_instance: str | None
    exit_code: int | None
    health: str
    runtime_host: str


@dataclass(frozen=True)
class LogSnapshot:
    stdout: bytes
    stderr: bytes
    truncated: bool = False


class RuntimeAdapter(Protocol):
    """Handles are deterministic, scoped, and rediscoverable after controller loss."""
    name: str
    async def start(self, handle: str, spec: LaunchSpec) -> Observation: ...
    async def observe(self, handle: str) -> Observation: ...
    async def logs(self, handle: str, max_bytes: int) -> LogSnapshot: ...
    async def stop(self, handle: str, grace_seconds: int = 5) -> Observation: ...
    async def remove(self, handle: str) -> None: ...


def bind_attempt(adapter: RuntimeAdapter, attempt) -> RuntimeAdapter:
    """Managed controls require a backend that fences individual launches."""
    if 'runtime_instance_id' not in attempt['remote']:
        return adapter
    bind = getattr(adapter, 'bind_attempt', None)
    if not callable(bind):
        raise RuntimeErrorCode('RUNTIME_CONTROL_UNSUPPORTED')
    return bind(attempt)


class SuspendableRuntimeAdapter(RuntimeAdapter, Protocol):
    """Optional native process freeze; resume preserves the observed instance."""
    async def pause(self, handle: str, process_instance: str) -> Observation: ...
    async def resume(self, handle: str, process_instance: str) -> Observation: ...


class ServiceEndpointRuntimeAdapter(RuntimeAdapter, Protocol):
    async def has_image(self, image: str) -> bool: ...

    async def endpoint(self, handle: str, port: int) -> str:
        """Return a reachable service URL for this adapter's deployment topology."""
        ...


class AdoptableRuntimeAdapter(RuntimeAdapter, Protocol):
    """Optional explicit existing-object binding; never launches or restarts it."""
    async def inspect_existing(self, native_id: str) -> dict: ...
    def bind_existing(self, handle: str, identity: dict) -> RuntimeAdapter: ...
