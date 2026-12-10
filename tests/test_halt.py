"""
AI Kill Switch Protocol — Unit Tests: halt execution (audit -> halt -> audit -> alert)
"""

import pytest

from integrations import halt as h
from integrations.audit_log import verify_chain


def _request(tier: int = 0) -> h.HaltRequest:
    return h.HaltRequest(
        trigger_id="AT-004",
        action="suspend_twin_inference",
        target_type="twin",
        target_id="twn-001",
        tier=tier,
        reason="drift",
        source_audit_event_id="src-1",
    )


class TestSuccessfulHalt:
    def test_adapter_receives_the_request(self, killswitch):
        result = h.request_halt(_request())
        assert result.success is True
        assert result.attempts == 1
        assert killswitch.adapter.requests[0].target_id == "twn-001"
        assert killswitch.adapter.requests[0].action == "suspend_twin_inference"

    def test_trigger_audited_before_halt_outcome(self, killswitch):
        h.request_halt(_request())
        types = killswitch.audit_types()
        assert types.index("KILL_SWITCH_TRIGGER") < types.index("KILL_SWITCH_HALT")
        assert verify_chain(killswitch.audit_path).ok

    def test_alert_sent_at_requested_tier(self, killswitch):
        h.request_halt(_request(tier=0))
        assert killswitch.alerts[0]["tier"] == 0
        assert killswitch.alerts[0]["trigger_id"] == "AT-004"

    def test_halt_outcome_records_sla(self, killswitch):
        result = h.request_halt(_request(tier=0))
        assert result.sla_ms == 500
        halt_record = next(
            r for r in killswitch.audit_records() if r["event_type"] == "KILL_SWITCH_HALT"
        )
        assert halt_record["details"]["halt_sla_ms"] == 500
        assert halt_record["details"]["sla_met"] is True

    def test_transient_failure_retried(self, killswitch):
        killswitch.adapter.fail_times = 1
        result = h.request_halt(_request())
        assert result.success is True
        assert result.attempts == 2
        assert result.escalated_tier is None


class TestFailedHalt:
    def test_persistent_failure_audited_and_escalated_to_tier_2(self, killswitch):
        killswitch.adapter.fail_times = 99
        result = h.request_halt(_request(tier=0))
        assert result.success is False
        assert result.attempts == 3
        assert result.escalated_tier == 2
        assert "KILL_SWITCH_HALT_FAILED" in killswitch.audit_types()
        assert killswitch.alerts[0]["tier"] == 2
        assert killswitch.alerts[0]["halt_reason"].startswith("HALT FAILED")

    def test_higher_tier_not_lowered_by_escalation(self, killswitch):
        killswitch.adapter.fail_times = 99
        result = h.request_halt(_request(tier=3))
        assert result.escalated_tier == 3

    def test_unconfigured_adapter_fails_loudly(self, killswitch):
        alerts = []
        engine = h.HaltEngine(
            h.UnconfiguredHaltAdapter(),
            dispatcher=lambda **kw: alerts.append(kw) or {},
            sleep=lambda _s: None,
        )
        result = engine.halt(_request())
        assert result.success is False
        assert alerts[0]["tier"] == 2
        assert "ORCHESTRATION_HALT_URL" in result.error

    def test_dispatcher_exception_does_not_hide_halt_result(self, killswitch):
        def boom(**_kw):
            raise RuntimeError("pager down")

        engine = h.HaltEngine(killswitch.adapter, dispatcher=boom, sleep=lambda _s: None)
        assert engine.halt(_request()).success is True


class TestAuditStoreFailure:
    def test_halt_proceeds_and_escalates_when_audit_store_fails(self, killswitch, monkeypatch):
        def broken_audit(_event):
            raise OSError("disk full")

        monkeypatch.setattr(h, "audit", broken_audit)
        result = h.request_halt(_request(tier=0))
        assert killswitch.adapter.requests, "halt must still be executed"
        assert result.success is True
        assert result.audit_ok is False
        assert result.escalated_tier == 2
        assert killswitch.alerts[0]["halt_reason"].startswith("AUDIT WRITE FAILED")


class TestHttpAdapter:
    def test_rejects_plain_http(self):
        with pytest.raises(ValueError, match="https"):
            h.HttpHaltAdapter("http://orchestrator.example/halt")

    def test_posts_request_json_with_bearer_token(self, monkeypatch):
        sent = {}

        class R:
            status_code = 202

        def fake_post(url, json=None, headers=None, timeout=None):
            sent.update(url=url, json=json, headers=headers, timeout=timeout)
            return R()

        monkeypatch.setattr(h.requests, "post", fake_post)
        h.HttpHaltAdapter("https://orch.example/halt", token="t0k").execute(_request())
        assert sent["url"] == "https://orch.example/halt"
        assert sent["json"]["trigger_id"] == "AT-004"
        assert sent["headers"]["Authorization"] == "Bearer t0k"

    def test_non_2xx_is_a_failed_halt(self, monkeypatch):
        class R:
            status_code = 503

        monkeypatch.setattr(h.requests, "post", lambda *a, **k: R())
        with pytest.raises(h.HaltError, match="503"):
            h.HttpHaltAdapter("https://orch.example/halt").execute(_request())

    def test_network_error_is_a_failed_halt(self, monkeypatch):
        def boom(*_a, **_k):
            raise h.requests.ConnectionError("refused")

        monkeypatch.setattr(h.requests, "post", boom)
        with pytest.raises(h.HaltError):
            h.HttpHaltAdapter("https://orch.example/halt").execute(_request())


class TestDefaultEngineFromEnvironment:
    def test_no_url_means_unconfigured_adapter(self, monkeypatch):
        monkeypatch.delenv("ORCHESTRATION_HALT_URL", raising=False)
        h.set_halt_engine(None)
        assert isinstance(h.get_halt_engine().adapter, h.UnconfiguredHaltAdapter)

    def test_url_means_http_adapter(self, monkeypatch):
        monkeypatch.setenv("ORCHESTRATION_HALT_URL", "https://orch.example/halt")
        h.set_halt_engine(None)
        assert isinstance(h.get_halt_engine().adapter, h.HttpHaltAdapter)
