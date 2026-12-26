"""Managed Agent service configuration and health; lifecycle via RuntimeAdapter."""
import asyncio
import os
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.tables import Agent, AgentRuntime, ManagedServiceCall
from app.runtime.database import RuntimeErrorCode
from app.services import managed_files, managed_runtime, service_runtime_config
from app.services.http_internal import internal_client


def _sync_agent_workspace(agent: Agent, config: service_runtime_config.ServiceSnapshot, directory: Path):
    workspace = Path(agent.workspace_path)
    workspace.mkdir(parents=True, exist_ok=True)
    config.install(directory)
    reserved = {"LLM_OPENAI_API_KEY", "LLM_MODELS_CONFIG_PATH", "LLM_DEFAULT_MODEL", "MCP_CONFIG_PATH"}
    env = {
        str(k): str(v) for k, v in (agent.env or {}).items()
        if v is not None and str(k).upper() not in reserved
    }
    env.update({
        "AGENT_WORKSPACE": "/workspace",
        "LLM_MODELS_CONFIG_PATH": "/run/dios/models.yaml",
        "LLM_DEFAULT_MODEL": config.model,
        "MCP_CONFIG_PATH": "/run/dios/mcp_servers.json",
        "DIOS_API": os.environ.get("DIOS_API_INTERNAL", "http://backend:8000"),
    })
    if agent.system_prompt:
        env["AGENT_SYSTEM_PROMPT"] = agent.system_prompt

    # 确保共享目录存在：供 service/task 容器通过子挂载访问
    (settings.workspace_root / "skills").mkdir(parents=True, exist_ok=True)
    (settings.workspace_root / "cli").mkdir(parents=True, exist_ok=True)

    return env


async def _health_check(url: str, retries: int = 20, interval: float = 1.0) -> bool:
    for _ in range(retries):
        try:
            async with internal_client(timeout=2) as client:
                if (await client.get(f"{url}/health")).status_code == 200:
                    return True
        except Exception:  # noqa: BLE001 - transient health observation
            pass
        await asyncio.sleep(interval)
    return False


async def ensure_running(agent_id: str, db: AsyncSession, *, call_id=None, config=None) -> str:
    from app.services.managed_admission import gate, validate_call
    if call_id:
        await validate_call(db, call_id, agent_id)
        return await _ensure_running(agent_id, db, call_id, config)
    async with gate(db):
        return await _ensure_running(agent_id, db, call_id, config)


async def _ensure_running(agent_id: str, db: AsyncSession, call_id, config) -> str:
    runtime_handle = managed_runtime.handle("service", agent_id)
    async with managed_runtime.exclusive(runtime_handle):
        runtime = await db.get(AgentRuntime, agent_id)
        if runtime and runtime.container_id != runtime_handle:
            raise RuntimeErrorCode("LEGACY_RUNTIME_REQUIRES_DRAIN")
        agent = await db.get(Agent, agent_id)
        if not agent or not agent.workspace_path:
            raise ValueError("Agent workspace is required")
        adapter = managed_runtime.managed_adapter()
        current = await adapter.observe(runtime_handle)
        if current.alive and current.state != "running":
            raise RuntimeErrorCode("RUNTIME_NOT_READY")
        config = config or await service_runtime_config.capture(db, agent)
        directory = service_runtime_config.config_dir(runtime_handle, Path(agent.workspace_path))
        if current.alive and not config.matches(directory, current.process_instance):
            # A previous call may still be streaming through the shared container.
            busy = await db.scalar(select(ManagedServiceCall.id).where(
                ManagedServiceCall.scope == settings.runtime_scope,
                ManagedServiceCall.agent_id == agent_id,
                ManagedServiceCall.state == "active",
                ManagedServiceCall.id != call_id,
            ).limit(1))
            if busy:
                raise RuntimeErrorCode("SERVICE_CONFIG_CHANGE_BUSY")
            current = await adapter.stop(runtime_handle, grace_seconds=10)
            if current.alive or current.state not in {"absent", "exited", "dead"}:
                raise RuntimeErrorCode("RUNTIME_STOP_UNCONFIRMED")
        if current.alive:
            url = await adapter.endpoint(runtime_handle, 8000)
        else:
            if current.state not in {"absent", "exited", "dead"}:
                raise RuntimeErrorCode("RUNTIME_START_UNCONFIRMED")
            if current.state != "absent":
                await managed_runtime.retain_logs(runtime_handle, Path(agent.workspace_path), current.process_instance)
                await adapter.remove(runtime_handle)
            # Upgrades can remove the runtime row before the first new launch.
            # Only the default per-Agent workspace has reserved generated filenames.
            workspace = Path(agent.workspace_path)
            if not directory.exists():
                for name in ("models.yaml", "mcp_servers.json"):
                    if workspace.resolve() == settings.workspace_root.resolve() / agent.id:
                        managed_files.remove_file(workspace, name)
                    elif (workspace / name).exists():
                        raise RuntimeErrorCode("SERVICE_LEGACY_CONFIG_REQUIRES_CLEANUP")
            env = _sync_agent_workspace(agent, config, directory)
            # Persist intent before starting; an uncertain start remains inspectable.
            if runtime is None:
                runtime = AgentRuntime(agent_id=agent_id, container_id=runtime_handle, url="", status="starting")
                db.add(runtime)
            else:
                runtime.status = "starting"
            await db.commit()
            spec = managed_runtime.launch_spec(
                "service", Path(agent.workspace_path), env, agent=agent
            )
            current = await adapter.start(runtime_handle, spec)
            url = await adapter.endpoint(runtime_handle, 8000)
            if current.process_instance:
                (directory / "process").write_text(current.process_instance, encoding="utf-8")
        if runtime is None:
            runtime = AgentRuntime(agent_id=agent_id, container_id=runtime_handle, url=url, status="starting")
            db.add(runtime)
        healthy = await _health_check(url)
        runtime.url, runtime.status = url, "running" if healthy else "error"
        await db.commit()
        if not healthy:
            observed = await adapter.stop(runtime_handle)
            if observed.alive or observed.state not in {"exited", "dead"}:
                raise RuntimeErrorCode("RUNTIME_STOP_UNCONFIRMED")
            await managed_runtime.retain_logs(runtime_handle, Path(agent.workspace_path), observed.process_instance)
            raise RuntimeErrorCode("RUNTIME_HEALTH_FAILED")
        return url


async def stop_agent(agent_id: str, db: AsyncSession) -> None:
    from app.services.managed_admission import assert_not_restoring
    await assert_not_restoring(db)
    runtime_handle = managed_runtime.handle("service", agent_id)
    async with managed_runtime.exclusive(runtime_handle):
        runtime = await db.get(AgentRuntime, agent_id)
        if not runtime:
            return
        if runtime.container_id != runtime_handle:
            raise RuntimeErrorCode("LEGACY_RUNTIME_REQUIRES_DRAIN")
        adapter = managed_runtime.managed_adapter()
        observed = await adapter.stop(runtime_handle, grace_seconds=10)
        if observed.alive or observed.state not in {"absent", "exited", "dead"}:
            raise RuntimeErrorCode("RUNTIME_STOP_UNCONFIRMED")
        agent = await db.get(Agent, agent_id)
        if observed.state != "absent" and agent and agent.workspace_path:
            await managed_runtime.retain_logs(runtime_handle, Path(agent.workspace_path), observed.process_instance)
        await adapter.remove(runtime_handle)
        if agent and agent.workspace_path:
            service_runtime_config.clear(service_runtime_config.config_dir(runtime_handle, Path(agent.workspace_path)))
        await db.delete(runtime)
        await db.commit()
