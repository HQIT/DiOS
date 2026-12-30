"""A Service may select an installed tag, never a Docker ID supplied by the caller."""

import unittest
from unittest.mock import AsyncMock, Mock, patch

from docker.errors import ImageNotFound, NotFound
from fastapi import HTTPException
from sqlalchemy import text

from app.api.os import agents
from app.config import settings
from app.db.database import _add_service_image
from app.models.schemas import AgentCreate, AgentUpdate
from app.models.tables import Agent
from app.runtime.database import RuntimeErrorCode
from app.runtime.docker_adapter import DockerRuntimeAdapter
from app.services import agent_runtime, managed_runtime
from tests import test_managed_runtime as fixtures


class ServiceImageTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ManagedRuntimeTests.asyncSetUp
    asyncTearDown = fixtures.ManagedRuntimeTests.asyncTearDown

    async def test_list_and_create_recheck_local_image(self):
        self.adapter.has_image.side_effect = lambda image: image == "local:a"
        with patch.object(settings, "service_images", ["local:a", "local:b"]):
            self.assertEqual(await agents.service_images(), ["local:a"])
            async with self.sessions() as db:
                for mode, image in [
                    ("service", "foreign"),
                    ("task", "local:a"),
                    ("service", "local:b"),
                ]:
                    with self.assertRaises(HTTPException) as error:
                        await agents.create_agent(
                            AgentCreate(name="x", mode=mode, service_image=image), db
                        )
                    self.assertEqual(
                        error.exception.status_code, 409 if image == "local:b" else 422
                    )
                created = await agents.create_agent(
                    AgentCreate(name="x", service_image="local:a"), db
                )
                self.assertEqual(created["service_image"], "local:a")
                changed = await agents.update_agent(created["id"], AgentUpdate(mode="task"), db)
                self.assertIsNone(changed["service_image"])

    async def test_default_does_not_require_docker_at_creation(self):
        async with self.sessions() as db:
            created = await agents.create_agent(AgentCreate(name="default"), db)
            self.assertIsNone(created["service_image"])
        self.adapter.has_image.assert_not_called()

    async def test_selected_tag_survives_default_change_and_is_checked_on_cold_start(
        self,
    ):
        self.adapter.has_image.return_value = True
        with patch.object(settings, "service_images", ["local:b"]):
            async with self.sessions() as db:
                agent = await agents.create_agent(
                    AgentCreate(name="b", service_image="local:b"), db
                )
        async with self.sessions() as db:
            with self.assertRaisesRegex(RuntimeErrorCode, "SERVICE_IMAGE_NOT_CONFIGURED"):
                await agent_runtime.ensure_running(agent["id"], db)
        self.adapter.start.assert_not_called()
        with (
            patch.object(settings, "service_images", ["local:b"]),
            patch.object(settings, "diagent_service_image", "local:new-default"),
            patch.object(agent_runtime, "_health_check", AsyncMock(return_value=True)),
        ):
            async with self.sessions() as db:
                await agent_runtime.ensure_running(agent["id"], db)
            self.assertEqual(self.adapter.start.call_args.args[1].image, "local:b")

    async def test_recreated_container_resolves_the_same_tag_again(self):
        client = Mock()
        client.info.return_value = {"ID": "host"}
        client.containers.get.side_effect = NotFound("absent")
        container = client.containers.create.return_value
        container.id, container.labels = "container", {}
        container.attrs = {"State": {"Status": "running", "StartedAt": "now"}}
        adapter = DockerRuntimeAdapter("test", client)
        agent = Agent(id="agent", service_image="local:dev")
        spec = managed_runtime.launch_spec("service", self.root / agent.id, {}, agent=agent)
        for image_id in ("first-build", "second-build"):
            client.images.get.return_value.id = image_id
            await adapter.start("service", spec)
            client.images.get.assert_called_with("local:dev")
            self.assertEqual(client.containers.create.call_args.args[0], image_id)
        client.images.get.side_effect = ImageNotFound("removed")
        with self.assertRaisesRegex(RuntimeErrorCode, "RUNTIME_IMAGE_MISSING"):
            await adapter.start("service", spec)
        self.assertEqual(client.containers.create.call_count, 2)

    async def test_local_lookup_never_pulls(self):
        client = Mock()
        client.images.get.side_effect = ImageNotFound("missing")
        self.assertFalse(await DockerRuntimeAdapter("test", client).has_image("local:a"))
        client.images.pull.assert_not_called()

    async def test_existing_rows_follow_default_after_migration(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("ALTER TABLE agents DROP COLUMN service_image"))
            await conn.run_sync(_add_service_image)
            await conn.run_sync(_add_service_image)
            self.assertIsNone(
                await conn.scalar(text("SELECT service_image FROM agents WHERE id='agent'"))
            )
