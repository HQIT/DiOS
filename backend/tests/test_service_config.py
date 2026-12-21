import json
import unittest
from unittest.mock import patch

import yaml
from sqlalchemy import select

from app.config import settings
from app.models.tables import Agent, LLMModel, ManagedServiceCall, McpServer
from app.runtime.database import RuntimeErrorCode
from app.services import agent_runtime, managed_runtime
from app.services import service_runtime_config as config
from tests import test_managed_runtime as fixtures


class ServiceConfigTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ManagedRuntimeTests.asyncSetUp
    asyncTearDown = fixtures.ManagedRuntimeTests.asyncTearDown

    async def test_selected_credentials_and_empty_mcp(self):
        async with self.sessions() as db:
            agent = await db.get(Agent, "agent")
            agent.mode = "service"
            agent.model = "procurement"
            db.add(
                LLMModel(name="procurement", model="qwen", base_url="http://a", api_key="selected")
            )
            db.add(LLMModel(name="other", model="qwen", base_url="http://b", api_key="other-key"))
            db.add(McpServer(name="unused", url="http://unused", transport="http"))
            await db.commit()
            plan = await config.capture(db, agent)
            self.assertEqual(plan.model, "qwen")
            models = yaml.safe_load(plan.files["models.yaml"])["models"]
            self.assertEqual(list(models), ["qwen"])
            self.assertEqual(models["qwen"]["api_key"], "selected")
            self.assertNotIn("selected", repr(plan))
            self.assertEqual(plan.files["mcp_servers.json"], "{}")
            for selector, code in [
                ("unknown", "MISSING"),
                ("", "AMBIGUOUS"),
                ("qwen", "AMBIGUOUS"),
            ]:
                with self.assertRaisesRegex(RuntimeErrorCode, code):
                    await config.selected_model(db, selector)

    async def test_model_selectors_and_mcp_conflicts(self):
        async with self.sessions() as db:
            model = await db.scalar(select(LLMModel))
            model.model = "provider-key"
            await db.commit()
            for selector in ("", model.id, model.name, model.model):
                self.assertEqual(await config.selected_model(db, selector), model)
            agent = await db.get(Agent, "agent")
            agent.mcp_server_ids = ["a", "b"]
            db.add(McpServer(id="a", name="erp", url="http://a", transport="http"))
            with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_MCP_MISSING"):
                await config.capture(db, agent)
            db.add(McpServer(id="b", name="erp", url="http://b", transport="http"))
            with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_MCP_NAME_CONFLICT"):
                await config.capture(db, agent)

    async def test_revoke_mcp_and_rotate_key_between_calls(self):
        self.stack.enter_context(patch.object(agent_runtime, "_health_check", return_value=True))
        directory = config.config_dir(
            managed_runtime.handle("service", "agent"), self.root / "agent"
        )
        async with self.sessions() as db:
            agent = await db.get(Agent, "agent")
            agent.mode = "service"
            agent.mcp_server_ids = ["erp"]
            agent.env = {"MCP_CONFIG_PATH": "/forged", "LLM_OPENAI_API_KEY": "other"}
            db.add(McpServer(id="erp", name="erp", url="http://erp", transport="http"))
            await db.commit()
            await agent_runtime.ensure_running("agent", db)
            first = self.adapter.start.call_args.args[1]
            self.assertEqual(first.environment["MCP_CONFIG_PATH"], "/run/dios/mcp_servers.json")
            self.assertNotIn("LLM_OPENAI_API_KEY", first.environment)
            self.assertFalse((self.root / "agent/models.yaml").exists())
            mcp = directory / "mcp_servers.json"
            self.assertEqual(list(json.loads(mcp.read_text())), ["erp"])
            self.adapter.observe.return_value = fixtures.observation()
            agent.mcp_server_ids = []
            await db.commit()
            await agent_runtime.ensure_running("agent", db)
            self.adapter.stop.assert_awaited_once()
            self.assertEqual(json.loads(mcp.read_text()), {})
            model = await db.scalar(select(LLMModel))
            model.api_key = "rotated"
            await db.commit()
            await agent_runtime.ensure_running("agent", db)
            self.assertEqual(self.adapter.start.await_count, 3)
            await agent_runtime.stop_agent("agent", db)
            self.assertFalse(mcp.exists())

    async def test_do_not_interrupt_an_active_call(self):
        async with self.sessions() as db:
            db.add(ManagedServiceCall(id="busy", scope=settings.runtime_scope, agent_id="agent"))
            await db.commit()
            self.adapter.observe.return_value = fixtures.observation()
            with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_CONFIG_CHANGE_BUSY"):
                await agent_runtime.ensure_running("agent", db)
            self.adapter.stop.assert_not_called()

    async def test_change_model_and_remove_legacy_configuration(self):
        self.stack.enter_context(patch.object(agent_runtime, "_health_check", return_value=True))
        async with self.sessions() as db:
            agent = await db.get(Agent, "agent")
            agent.mode, agent.model = "service", "fixture"
            db.add(LLMModel(name="second", model="other", base_url="http://other"))
            await db.commit()
            await agent_runtime.ensure_running("agent", db)
            directory = config.config_dir(
                managed_runtime.handle("service", agent.id), self.root / "agent"
            )
            config.clear(directory)
            directory.rmdir()
            legacy = self.root / "agent/models.yaml"
            legacy.write_text("old credentials")
            self.adapter.observe.return_value = fixtures.observation()
            agent.model = "second"
            await db.commit()
            await agent_runtime.ensure_running("agent", db)
            self.assertFalse(legacy.exists())
            self.assertEqual(
                self.adapter.start.call_args.args[1].environment["LLM_DEFAULT_MODEL"], "other"
            )
            self.assertEqual(
                list(yaml.safe_load((directory / "models.yaml").read_text())["models"]), ["other"]
            )

    async def test_unconfirmed_stop_never_restarts(self):
        self.adapter.observe.return_value = self.adapter.stop.return_value = fixtures.observation()
        async with self.sessions() as db:
            with self.assertRaisesRegex(RuntimeErrorCode, "RUNTIME_STOP_UNCONFIRMED"):
                await agent_runtime.ensure_running("agent", db)
        self.adapter.start.assert_not_called()
