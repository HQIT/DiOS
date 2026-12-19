"""Optional Worker socket mount. Keep the original resident adapter digest stable."""
import os
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from .adapter import Mount
from .database import RuntimeErrorCode
from .resident_docker import ResidentDocker
from .store import digest
from .worker_tool_channel import MOUNT_PATH, SOCKET_ENV


class ResidentToolDocker(ResidentDocker):
    name = "resident-docker-tools-v1"

    def tool_directory(self, handle):
        parent = Path("/tmp") / ("dios-tools-" + str(os.getuid()))
        return parent / ("resident-" + digest([self.scope, handle])[:32])

    def _submission(self, spec, previous=None):
        channel = Mount(str(self.tool_directory(self._handle)), MOUNT_PATH, True)
        if spec.mounts != (channel,) or spec.environment.get(SOCKET_ENV) != MOUNT_PATH + "/channel.sock":
            raise RuntimeErrorCode("ADAPTER_BINDING_INVALID")
        return super()._submission(replace(spec, mounts=()), previous)

    async def remove(self, handle):
        await super().remove(handle)
        # An active listener still owns its directory until Worker cleanup.
        with suppress(OSError):
            self.tool_directory(handle).rmdir()
