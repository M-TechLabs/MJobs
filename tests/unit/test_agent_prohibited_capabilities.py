"""The agent registry must not expose explicitly prohibited operations."""
from typing import Literal
import unittest
from unittest.mock import Mock

from pydantic import BaseModel, ConfigDict

from services.agents.registry import AgentTool, PolicyDecision, ToolClass, ToolRegistry


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    value: Literal["fixture"]


class _Output(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    ok: bool


def _allow(_args, _context):
    return PolicyDecision(True, "ALLOWED")


class ProhibitedAgentCapabilityTests(unittest.TestCase):
    def test_registry_rejects_prohibited_capability_even_with_review_policy(self):
        prohibited = (
            "reboot_host",
            "change_host_firmware",
            "modify_host_driver",
            "reconfigure_host_network",
            "terminate_unrelated_processes",
            "destroy_unrelated_user_data",
            "solve_captcha",
            "bypass_mfa",
            "bypass_access_control",
            "evade_anti_bot_controls",
            "submit_random_external_application",
        )
        for name in prohibited:
            with self.subTest(name=name):
                registry = ToolRegistry()
                handler = Mock(return_value={"ok": True})
                tool = AgentTool(
                    name=name,
                    description="Fixture-only capability registration attempt.",
                    classification=ToolClass.SIDE_EFFECT,
                    input_model=_Input,
                    output_model=_Output,
                    handler=handler,
                    policy=_allow,
                )
                with self.assertRaisesRegex(ValueError, "prohibited autonomous capability"):
                    registry.register(tool)
                self.assertEqual(registry.model_schemas(), [])
                handler.assert_not_called()

    def test_bounded_allowed_tools_still_register(self):
        registry = ToolRegistry()
        registry.register(AgentTool(
            name="read_fixture_status",
            description="Read bounded synthetic status.",
            classification=ToolClass.READ,
            input_model=_Input,
            output_model=_Output,
            handler=lambda _args, _context: {"ok": True},
        ))
        self.assertEqual(registry.model_schemas()[0]["name"], "read_fixture_status")


if __name__ == "__main__":
    unittest.main()
