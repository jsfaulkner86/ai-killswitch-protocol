"""
AI Kill Switch Protocol — Unit Tests: IoT Validator
The Faulkner Group | Version 1.0.0 | 2026-04-06
"""

import json
import logging
import math

import pytest

from integrations.iot_validator import PLAUSIBILITY_RULES, validate_reading


class TestValidateReading:
    def test_valid_reading_passes(self, valid_reading):
        result = validate_reading("stream-001", "bedside_monitor", valid_reading)
        assert result.valid is True
        assert result.trigger_fired is False
        assert result.violations == []

    def test_implausible_heart_rate_fires_trigger(self):
        reading = {"heart_rate_bpm": 350}
        result = validate_reading("stream-001", "bedside_monitor", reading)
        assert result.valid is False
        assert result.trigger_fired is True
        assert result.trigger_id == "AT-005"
        assert any("heart_rate_bpm" in v for v in result.violations)

    def test_multiple_violations_all_reported(self, implausible_reading):
        result = validate_reading("stream-001", "bedside_monitor", implausible_reading)
        assert result.trigger_fired is True
        assert len(result.violations) == 3

    def test_non_numeric_value_fires_trigger(self, non_numeric_reading):
        result = validate_reading("stream-001", "wearable", non_numeric_reading)
        assert result.trigger_fired is True
        assert "non-numeric" in result.violations[0]

    def test_unknown_metric_alongside_known_passes(self, partial_reading):
        result = validate_reading("stream-001", "wearable", partial_reading)
        assert result.valid is True
        assert result.trigger_fired is False
        assert result.unrecognized_metrics == ["unknown_sensor_xyz"]

    @pytest.mark.parametrize("metric", sorted(PLAUSIBILITY_RULES))
    def test_boundaries_are_inclusive(self, metric):
        rules = PLAUSIBILITY_RULES[metric]
        for value in (rules["min"], rules["max"]):
            result = validate_reading("stream-001", "bedside_monitor", {metric: value})
            assert result.valid is True, f"{metric}={value} should be plausible"

    @pytest.mark.parametrize("metric", sorted(PLAUSIBILITY_RULES))
    def test_just_outside_boundaries_fires_trigger(self, metric):
        rules = PLAUSIBILITY_RULES[metric]
        for value in (rules["min"] - 0.1, rules["max"] + 0.1):
            result = validate_reading("stream-001", "bedside_monitor", {metric: value})
            assert result.trigger_fired is True, f"{metric}={value} should fire AT-005"


class TestFailClosed:
    """Sensor faults and malformed readings must quarantine the stream, never pass."""

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
    def test_non_finite_value_fires_trigger(self, bad):
        result = validate_reading("stream-001", "bedside_monitor", {"heart_rate_bpm": bad})
        assert result.valid is False
        assert result.trigger_fired is True
        assert "non-finite" in result.violations[0]

    @pytest.mark.parametrize("flag", [True, False])
    def test_boolean_value_fires_trigger(self, flag):
        # bool is an int subclass in Python; a boolean is never a valid vital sign.
        result = validate_reading("stream-001", "bedside_monitor", {"spo2_percent": flag})
        assert result.trigger_fired is True
        assert "non-numeric" in result.violations[0]

    def test_none_value_fires_trigger(self):
        result = validate_reading("stream-001", "bedside_monitor", {"heart_rate_bpm": None})
        assert result.trigger_fired is True

    def test_empty_reading_fires_trigger(self):
        result = validate_reading("stream-001", "bedside_monitor", {})
        assert result.valid is False
        assert result.trigger_fired is True

    def test_only_unrecognized_metrics_fires_trigger(self):
        result = validate_reading("stream-001", "new_device", {"mystery_metric": 42})
        assert result.valid is False
        assert result.trigger_fired is True
        assert result.unrecognized_metrics == ["mystery_metric"]

    def test_unrecognized_metrics_are_logged_for_review(self, partial_reading, caplog):
        with caplog.at_level(logging.WARNING, logger="aksp.iot_validator"):
            validate_reading("stream-001", "wearable", partial_reading)
        assert any("UNRECOGNIZED_METRIC" in r.getMessage() for r in caplog.records)


class TestAuditOrdering:
    def test_audit_event_written_before_halt_trigger(self, caplog):
        with caplog.at_level(logging.INFO, logger="aksp.iot_validator"):
            result = validate_reading("stream-001", "bedside_monitor", {"heart_rate_bpm": 350})
        events = [json.loads(r.getMessage()) for r in caplog.records]
        types = [e["event_type"] for e in events]
        assert types.index("IOT_VALIDATION") < types.index("KILL_SWITCH_TRIGGER")
        halt = events[types.index("KILL_SWITCH_TRIGGER")]
        assert halt["audit_event_id"] == result.audit_event_id
        assert halt["trigger_id"] == "AT-005"

    def test_no_halt_event_for_valid_reading(self, valid_reading, caplog):
        with caplog.at_level(logging.INFO, logger="aksp.iot_validator"):
            validate_reading("stream-001", "bedside_monitor", valid_reading)
        types = [json.loads(r.getMessage())["event_type"] for r in caplog.records]
        assert "KILL_SWITCH_TRIGGER" not in types

    def test_audit_trail_ordering_and_quarantine_request(self, killswitch):
        validate_reading("stream-001", "bedside_monitor", {"heart_rate_bpm": 350})
        types = killswitch.audit_types()
        assert types.index("IOT_VALIDATION") < types.index("KILL_SWITCH_TRIGGER")
        assert types.index("KILL_SWITCH_TRIGGER") < types.index("KILL_SWITCH_HALT")
        sent = killswitch.adapter.requests
        assert len(sent) == 1
        assert sent[0].action == "quarantine_stream_halt_dependent_agents"
        assert (sent[0].target_type, sent[0].target_id) == ("stream", "stream-001")

    def test_first_impossible_reading_quarantines_immediately(self, killswitch):
        result = validate_reading("stream-001", "bedside_monitor", {"heart_rate_bpm": 350})
        assert result.trigger_fired is True
        assert len(killswitch.adapter.requests) == 1

    def test_valid_reading_sends_no_halt(self, valid_reading, killswitch):
        validate_reading("stream-001", "bedside_monitor", valid_reading)
        assert killswitch.adapter.requests == []
        assert killswitch.audit_types() == ["IOT_VALIDATION"]
