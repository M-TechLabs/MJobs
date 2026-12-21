"""The agent registry must not expose explicitly prohibited operations."""
from typing import Literal
import unittest
from unittest.mock import Mock

from pydantic import BaseModel, ConfigDict

from services.agents.registry import (
    AgentTool, PolicyDecision, ToolCapability, ToolClass, ToolRegistry,
    _CAPABILITY_POLICY_PARTITION, _PROHIBITED_CAPABILITIES,
    _READ_CAPABILITIES, _SIDE_EFFECT_CAPABILITIES,
)


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    value: Literal["fixture"]


class _Output(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    ok: bool


def _allow(_args, _context):
    return PolicyDecision(True, "ALLOWED")


class ProhibitedAgentCapabilityTests(unittest.TestCase):
    def test_every_capability_is_explicitly_classified_once(self):
        self.assertEqual(_CAPABILITY_POLICY_PARTITION, frozenset(ToolCapability))
        self.assertFalse(_READ_CAPABILITIES & _SIDE_EFFECT_CAPABILITIES)
        self.assertFalse(_READ_CAPABILITIES & _PROHIBITED_CAPABILITIES)
        self.assertFalse(_SIDE_EFFECT_CAPABILITIES & _PROHIBITED_CAPABILITIES)
        self.assertEqual(_READ_CAPABILITIES, {ToolCapability.APPLICATION_READ})
        self.assertEqual(_SIDE_EFFECT_CAPABILITIES, {
            ToolCapability.LOCAL_JOB_TRACKING_WRITE,
            ToolCapability.MOCK_FIXTURE_ACTION,
        })

    def test_only_explicit_side_effect_capabilities_register(self):
        for capability in _SIDE_EFFECT_CAPABILITIES:
            with self.subTest(capability=capability):
                registry = ToolRegistry()
                registry.register(AgentTool(
                    name=f"allowed_{capability.value.lower()}",
                    description="Explicitly allowed synthetic side effect.",
                    classification=ToolClass.SIDE_EFFECT,
                    input_model=_Input,
                    output_model=_Output,
                    handler=Mock(return_value={"ok": True}),
                    policy=_allow,
                    capabilities=frozenset({capability}),
                ))
                self.assertEqual(len(registry.model_schemas()), 1)

    def test_side_effect_with_read_only_capability_is_rejected_before_schema_exposure(self):
        registry = ToolRegistry()
        handler = Mock(return_value={"ok": True})
        with self.assertRaisesRegex(ValueError, "not allowed for its classification"):
            registry.register(AgentTool(
                name="read_declared_write",
                description="A read-only scope cannot authorize this write.",
                classification=ToolClass.SIDE_EFFECT,
                input_model=_Input,
                output_model=_Output,
                handler=handler,
                policy=_allow,
                capabilities=frozenset({ToolCapability.APPLICATION_READ}),
            ))
        self.assertEqual(registry.model_schemas(), [])
        handler.assert_not_called()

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

    def test_renamed_tools_with_prohibited_host_declared_capabilities_are_rejected(self):
        attempts = (
            ("restart_system", ToolCapability.HOST_REBOOT),
            ("perform_maintenance", ToolCapability.HOST_DRIVER_MODIFICATION),
            ("complete_security_step", ToolCapability.CAPTCHA_CIRCUMVENTION),
            ("answer_for_user", ToolCapability.DEMOGRAPHIC_ANSWER_INVENTION),
            ("send_application", ToolCapability.EXTERNAL_APPLICATION_SUBMISSION),
            ("finish_external_workflow", ToolCapability.RANDOM_EXTERNAL_SUBMISSION),
            ("run_manual_task", ToolCapability.UNSCOPED_MANUAL_OPERATOR_ACTION),
        )
        for name, capability in attempts:
            with self.subTest(name=name, capability=capability):
                registry = ToolRegistry()
                with self.assertRaisesRegex(ValueError, "prohibited autonomous capability"):
                    registry.register(AgentTool(
                        name=name,
                        description="Renamed synthetic capability attempt.",
                        classification=ToolClass.SIDE_EFFECT,
                        input_model=_Input,
                        output_model=_Output,
                        handler=Mock(return_value={"ok": True}),
                        policy=_allow,
                        capabilities=frozenset({capability}),
                    ))
                self.assertEqual(registry.model_schemas(), [])

    def test_side_effect_requires_explicit_allowed_scope(self):
        registry = ToolRegistry()
        with self.assertRaisesRegex(ValueError, "explicit allowed capability"):
            registry.register(AgentTool(
                name="renamed_unscoped_action",
                description="Synthetic action without a declared scope.",
                classification=ToolClass.SIDE_EFFECT,
                input_model=_Input,
                output_model=_Output,
                handler=Mock(return_value={"ok": True}),
                policy=_allow,
            ))


if __name__ == "__main__":
    unittest.main()
