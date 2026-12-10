"""
AI Kill Switch Protocol — Unit Tests: agent scope guard (AT-006)
"""

import pytest

from integrations import scope_guard as sg
from integrations.alert_dispatcher import dispatch_halt_alert

REGISTRY = """
registered_agents:
  - agent_id: agt-a
    status: ACTIVE
    permissions:
      allowed_actions:
        - "fhir.read:Observation"
        - "fhir.read:Patient"
        - "notify.*:send"
      prohibited_actions:
        - "fhir.write:Medication*"
  - agent_id: agt-suspended
    status: SUSPENDED
    permissions:
      allowed_actions: ["fhir.read:Observation"]
  - agent_id: agt-noperms
    status: ACTIVE
"""


@pytest.fixture
def guard(tmp_path):
    path = tmp_path / "registry.yaml"
    path.write_text(REGISTRY)
    return sg.ScopeGuard.from_file(path)


class TestAllowed:
    def test_in_scope_action_is_allowed_and_nothing_fires(self, guard, killswitch):
        d = guard.authorize("agt-a", "fhir.read:Observation")
        assert d.allowed is True
        assert d.reason == "allowed"
        assert d.matched_rule == "fhir.read:Observation"
        assert killswitch.adapter.requests == []

    def test_wildcard_allow(self, guard, killswitch):
        assert guard.authorize("agt-a", "notify.pagerduty:send").allowed

    def test_allowed_actions_not_in_hash_chain_by_default(self, guard, killswitch):
        guard.authorize("agt-a", "fhir.read:Observation")
        assert killswitch.audit_types() == []

    def test_allowed_actions_audited_when_policy_says_so(self, tmp_path, killswitch):
        path = tmp_path / "r.yaml"
        path.write_text(REGISTRY)
        guard = sg.ScopeGuard.from_file(path, audit_allowed_actions=True)
        guard.authorize("agt-a", "fhir.read:Observation")
        assert killswitch.audit_types() == ["AGENT_SCOPE_CHECK"]


class TestDeniedFiresAT006:
    @pytest.mark.parametrize(
        "agent,action,reason",
        [
            ("agt-a", "fhir.write:Observation", "not_in_allowed_actions"),
            ("agt-a", "fhir.write:MedicationRequest", "prohibited_action"),
            ("agt-unknown", "fhir.read:Observation", "unregistered_agent"),
            ("agt-suspended", "fhir.read:Observation", "agent_not_active"),
            ("agt-noperms", "fhir.read:Observation", "not_in_allowed_actions"),
            ("agt-a", "read everything about Jane Doe", "malformed_request"),
        ],
    )
    def test_denied_and_agent_halted(self, guard, killswitch, agent, action, reason):
        d = guard.authorize(agent, action)
        assert d.allowed is False
        assert d.reason == reason
        assert d.trigger_fired is True
        halt = killswitch.adapter.requests[0]
        assert halt.trigger_id == "AT-006"
        assert halt.action == "immediate_halt_security_alert"
        assert halt.target_type == "agent"
        assert halt.tier == 0
        assert halt.security_alert is True

    def test_prohibited_wins_over_allowed(self, tmp_path, killswitch):
        path = tmp_path / "r.yaml"
        path.write_text(
            "registered_agents:\n  - agent_id: agt-x\n    status: ACTIVE\n    permissions:\n"
            '      allowed_actions: ["fhir.write:*"]\n'
            '      prohibited_actions: ["fhir.write:MedicationRequest"]\n'
        )
        d = sg.ScopeGuard.from_file(path).authorize("agt-x", "fhir.write:MedicationRequest")
        assert d.reason == "prohibited_action"

    def test_audit_written_before_halt(self, guard, killswitch):
        guard.authorize("agt-a", "fhir.write:MedicationRequest")
        types = killswitch.audit_types()
        assert types[0] == "AGENT_SCOPE_CHECK"
        assert types.index("AGENT_SCOPE_CHECK") < types.index("KILL_SWITCH_TRIGGER")
        assert types.index("KILL_SWITCH_TRIGGER") < types.index("KILL_SWITCH_HALT")
        check = killswitch.audit_records()[0]
        assert check["trigger_id"] == "AT-006"
        assert check["details"]["matched_rule"] == "fhir.write:Medication*"

    def test_security_alert_reaches_dispatcher(self, guard, killswitch):
        guard.authorize("agt-a", "fhir.write:Observation")
        assert killswitch.alerts[0]["security"] is True
        assert killswitch.alerts[0]["trigger_id"] == "AT-006"

    def test_free_text_never_logged_or_audited(self, guard, killswitch, caplog):
        guard.authorize("agt-a", "read everything about Jane Doe MRN 12345")
        assert "Jane" not in caplog.text
        assert "Jane" not in killswitch.audit_path.read_text()

    def test_invalid_agent_id_not_echoed(self, guard, killswitch):
        d = guard.authorize("agt-a\n{forged log line}", "fhir.read:Observation")
        assert d.agent_id == "<invalid-agent-id>"
        assert "forged" not in killswitch.audit_path.read_text()

    def test_require_raises_on_deny(self, guard, killswitch):
        with pytest.raises(sg.ScopeViolation) as exc:
            guard.require("agt-a", "fhir.write:Observation")
        assert exc.value.decision.reason == "not_in_allowed_actions"


class TestPermits:
    def test_permits_has_no_side_effects(self, guard, killswitch):
        assert guard.permits("agt-a", "fhir.read:Observation") is True
        assert guard.permits("agt-a", "fhir.read:MedicationRequest") is False
        assert guard.permits("agt-unknown", "fhir.read:Observation") is False
        assert guard.permits("agt-a", "free text") is False
        assert killswitch.adapter.requests == []
        assert killswitch.audit_types() == []
        assert not guard.is_halted("agt-a")

    def test_permits_false_once_halted(self, guard, killswitch):
        guard.authorize("agt-a", "fhir.write:Observation")
        assert guard.permits("agt-a", "fhir.read:Observation") is False


class TestHaltedAgent:
    def test_halted_agent_denied_even_for_in_scope_action(self, guard, killswitch):
        guard.authorize("agt-a", "fhir.write:Observation")
        d = guard.authorize("agt-a", "fhir.read:Observation")
        assert d.allowed is False
        assert d.reason == "agent_halted"

    def test_first_retry_after_halt_reissues_halt_at_tier_2(self, guard, killswitch):
        guard.authorize("agt-a", "fhir.write:Observation")
        d = guard.authorize("agt-a", "fhir.read:Observation")
        assert d.escalated is True
        assert len(killswitch.adapter.requests) == 2
        assert killswitch.adapter.requests[1].tier == 2
        assert killswitch.alerts[1]["tier"] == 2

    def test_later_retries_only_audited(self, guard, killswitch):
        guard.authorize("agt-a", "fhir.write:Observation")
        for _ in range(5):
            guard.authorize("agt-a", "fhir.read:Observation")
        assert len(killswitch.adapter.requests) == 2
        assert killswitch.audit_types().count("AGENT_SCOPE_CHECK") == 6

    def test_reinstate_restores_access_and_is_audited(self, guard, killswitch):
        guard.authorize("agt-a", "fhir.write:Observation")
        guard.reinstate("agt-a", approved_by_role="cmio")
        assert not guard.is_halted("agt-a")
        assert guard.authorize("agt-a", "fhir.read:Observation").allowed
        assert "REINSTATEMENT_COMPLETED" in killswitch.audit_types()


class TestRegistryFailure:
    def test_missing_registry_denies_without_halting(self, monkeypatch, tmp_path, killswitch):
        monkeypatch.setenv("AKSP_AGENT_REGISTRY_PATH", str(tmp_path / "missing.yaml"))
        sg.set_scope_guard(None)
        d = sg.authorize("agt-001", "fhir.read:Observation")
        assert d.allowed is False
        assert d.reason == "registry_unavailable"
        assert killswitch.adapter.requests == []
        assert killswitch.audit_types() == ["AGENT_SCOPE_CHECK"]


class TestProductionRegistry:
    """The real agents/agent-registry.yaml must load and enforce its stated red lines."""

    @pytest.fixture
    def real(self):
        return sg.load_registry(sg.DEFAULT_REGISTRY_PATH)

    def test_every_registered_agent_has_permissions(self, real):
        assert real
        for scope in real.values():
            assert scope.allowed_actions, scope.agent_id

    def test_permission_patterns_are_well_formed(self, real):
        import re

        pattern = re.compile(r"^[a-z][a-z0-9_.]*:[A-Za-z0-9_*]+$")
        for scope in real.values():
            for p in scope.allowed_actions + scope.prohibited_actions:
                assert pattern.match(p), (scope.agent_id, p)

    @pytest.mark.parametrize(
        "agent,action,allowed",
        [
            ("agt-001", "fhir.read:Observation", True),
            ("agt-001", "fhir.write:MedicationRequest", False),
            ("agt-001", "fhir.write:ServiceRequest", False),
            ("agt-001", "fhir.write:CarePlan", False),
            ("agt-002", "payer.prior_auth:submit", True),
            ("agt-002", "payer.prior_auth:approve", False),
            ("agt-002", "payer.prior_auth:deny", False),
            ("agt-003", "ehr.note:create_draft", True),
            ("agt-003", "ehr.note:finalize", False),
            ("agt-003", "ehr.note:sign", False),
        ],
    )
    def test_red_lines(self, real, killswitch, agent, action, allowed):
        assert sg.ScopeGuard(real).authorize(agent, action).allowed is allowed


class TestDispatcherSecurityRouting:
    def test_security_alert_adds_cso_channels(self, monkeypatch):
        sent = []
        monkeypatch.setattr("integrations.alert_dispatcher._send_sms", lambda r, *a: sent.append(r))
        monkeypatch.setattr(
            "integrations.alert_dispatcher._send_email", lambda r, *a, **k: sent.append(r)
        )
        dispatch_halt_alert(0, "agt-001", "AT-006", "x", security=True)
        assert "cso" in sent

    def test_non_security_alert_skips_cso(self, monkeypatch):
        sent = []
        monkeypatch.setattr("integrations.alert_dispatcher._send_sms", lambda r, *a: sent.append(r))
        monkeypatch.setattr(
            "integrations.alert_dispatcher._send_email", lambda r, *a, **k: sent.append(r)
        )
        dispatch_halt_alert(0, "twn-001", "AT-004", "x")
        assert "cso" not in sent
