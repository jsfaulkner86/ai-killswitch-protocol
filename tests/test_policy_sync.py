"""
AI Kill Switch Protocol — Policy/code sync tests

protocol/killswitch-policy.yaml is the source of truth. These tests fail if
the code and the policy disagree, so spec drift can't recur silently.
"""

from pathlib import Path

import numpy as np
import pytest
import yaml

from digital_twins import fhir_sync_monitor
from digital_twins.drift_detection import evaluate_drift
from integrations import halt
from integrations.iot_validator import validate_reading

POLICY_PATH = Path(__file__).resolve().parents[1] / "protocol" / "killswitch-policy.yaml"


@pytest.fixture(scope="module")
def policy() -> dict:
    merged: dict = {}
    for doc in yaml.safe_load_all(POLICY_PATH.read_text()):
        if doc:
            merged.update(doc)
    return merged


@pytest.fixture(scope="module")
def triggers(policy) -> dict:
    return {t["id"]: t for t in policy["trigger_conditions"]["automated_triggers"]}


def test_at003_threshold_matches_policy(triggers):
    assert fhir_sync_monitor.AT003_CONSECUTIVE_FAILURES == triggers["AT-003"]["threshold"]
    assert fhir_sync_monitor.ACTION == triggers["AT-003"]["action"]


def test_at004_halt_action_matches_policy(triggers, killswitch):
    rng = np.random.default_rng(0)
    evaluate_drift("twn-001", rng.normal(0.5, 0.1, 500), rng.normal(5.0, 0.1, 500))
    sent = killswitch.adapter.requests[0]
    assert sent.trigger_id == "AT-004"
    assert sent.action == triggers["AT-004"]["action"]
    assert sent.tier == triggers["AT-004"]["tier"]


def test_at005_halt_action_matches_policy(triggers, killswitch):
    validate_reading("stream-001", "monitor", {"heart_rate_bpm": 350})
    sent = killswitch.adapter.requests[0]
    assert sent.trigger_id == "AT-005"
    assert sent.action == triggers["AT-005"]["action"]
    assert sent.tier == triggers["AT-005"]["tier"]


def test_at005_is_per_reading_in_policy(triggers):
    assert triggers["AT-005"]["evaluation"] == "per_reading"
    assert not any("sustained" in e for e in triggers["AT-005"].get("examples", []))


def test_halt_sla_matches_policy(policy):
    sla = policy["halt_sla"]
    assert halt.HALT_SLA_MS[0] == sla["tier_0_auto_halt_ms"]
    assert halt.HALT_SLA_MS[1] == sla["tier_1_clinician_halt_ms"]
    assert halt.HALT_SLA_MS[2] == sla["tier_2_cmio_halt_ms"]
    assert halt.HALT_SLA_MS[3] == sla["tier_3_full_shutdown_min"] * 60 * 1000


def test_halt_failure_escalation_matches_policy(policy):
    execution = policy["halt_execution"]
    assert (
        halt.ESCALATION_TIER_ON_FAILURE == execution["on_halt_failure"]["escalate_alerts_to_tier"]
    )
    assert execution["when_unconfigured"] == "treat_as_failed_halt"


def test_at006_matches_policy(triggers):
    from integrations import scope_guard

    at006 = triggers["AT-006"]
    assert scope_guard.TRIGGER_ID == at006["id"]
    assert scope_guard.ACTION == at006["action"]
    assert scope_guard.TIER == at006["tier"]
    assert at006["default"] == "deny"
    assert at006["evaluation"] == "pre_action_gate"
    assert at006["halted_agent_retry"]["escalate_alerts_to_tier"] == halt.ESCALATION_TIER_ON_FAILURE


def test_security_trigger_notifies_cso(policy):
    recipients = [n["notify"] for n in policy["notification_requirements"]["on_security_trigger"]]
    assert "cso" in recipients


def test_input_completeness_matches_policy(policy):
    """Missing inputs are audited, never halt, and the audit event type exists in the schema."""
    section = policy["input_completeness"]
    assert section["on_missing_input"]["halt"] is False
    assert section["on_missing_input"]["agent_must_abstain"] is True
    event = section["on_missing_input"]["audit_event"]
    schema: dict = {}
    schema_path = POLICY_PATH.parents[1] / "governance" / "audit-log-schema.yaml"
    for doc in yaml.safe_load_all(schema_path.read_text()):
        if doc:
            schema.update(doc)
    event_types = schema["base_event_schema"]["required_fields"]["event_type"]["allowed_values"]
    assert event in event_types
