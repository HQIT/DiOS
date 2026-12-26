"""Resolve one Service launch, with private files outside its writable workspace."""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml
from sqlalchemy import select

from app.config import settings
from app.models.tables import Agent, LLMModel, McpServer
from app.runtime.database import RuntimeErrorCode
from app.services import managed_files
from app.services.mcp_config import servers_to_mcp_config


async def selected_model(db, selector: str) -> LLMModel:
    # Existing records use the ID, the console name or the provider's model key.
    columns = (LLMModel.id, LLMModel.name, LLMModel.model) if selector else (None,)
    for column in columns:
        query = select(LLMModel)
        if column is not None:
            query = query.where(column == selector)
        rows = list(await db.scalars(query.limit(2)))
        if len(rows) > 1:
            raise RuntimeErrorCode("SERVICE_MODEL_AMBIGUOUS")
        if rows:
            return rows[0]
    raise RuntimeErrorCode("SERVICE_MODEL_MISSING")


@dataclass(frozen=True)
class ServiceSnapshot:
    model: str
    files: dict[str, str] = field(repr=False)

    def matches(self, directory: Path, process: str | None) -> bool:
        if not process:
            return False
        try:
            expected = {**self.files, "process": process}
            return all(
                managed_files.read_file(directory, name) == value.encode()
                for name, value in expected.items()
            )
        except FileNotFoundError:
            return False

    def install(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
        managed_files.remove_file(directory, "process")
        for name, value in self.files.items():
            with NamedTemporaryFile(dir=directory, delete_on_close=False) as tmp:
                tmp.write(value.encode())
                tmp.close()
                # Host directory is private. Only these files are mounted into the image.
                os.chmod(tmp.name, 0o444)
                os.replace(tmp.name, directory / name)


def config_dir(handle: str, workspace: Path) -> Path:
    root = settings.workspace_root.resolve() / ".service-config"
    directory = root / handle
    path = workspace.resolve()
    if (
        root.is_symlink()
        or directory.is_symlink()
        or path.is_relative_to(root)
        or root.is_relative_to(path)
    ):
        raise RuntimeErrorCode("INVALID_WORKSPACE_PATH")
    return directory


def clear(directory: Path):
    for name in ("models.yaml", "mcp_servers.json", "process"):
        managed_files.remove_file(directory, name)


async def capture(db, agent: Agent) -> ServiceSnapshot:
    model = await selected_model(db, agent.model)
    if not model.model.strip():
        raise RuntimeErrorCode("SERVICE_MODEL_MISSING")
    ids = set(agent.mcp_server_ids or [])
    servers = []
    if ids:
        servers = list(await db.scalars(select(McpServer).where(McpServer.id.in_(ids))))
        if len(servers) != len(ids):
            raise RuntimeErrorCode("SERVICE_MCP_MISSING")
    connections = servers_to_mcp_config(servers)
    if len(connections) != len(servers):
        raise RuntimeErrorCode("SERVICE_MCP_NAME_CONFLICT")
    entry = {
        "provider": model.provider or "openai",
        "model": model.model,
        "base_url": model.base_url,
        **({"api_key": model.api_key} if model.api_key else {}),
    }
    return ServiceSnapshot(
        model.model,
        {
            "models.yaml": yaml.safe_dump({"models": {model.model: entry}}, allow_unicode=True),
            "mcp_servers.json": json.dumps(connections, ensure_ascii=False, sort_keys=True),
        },
    )
