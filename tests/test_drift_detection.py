"""
AI Kill Switch Protocol — Unit Tests: Drift Detection
The Faulkner Group | Version 1.0.0 | 2026-04-06
"""

import json
import logging
import math

import numpy as np
import pytest

from digital_twins.drift_detection import (
    KL_HALT_THRESHOLD,
    PSI_HALT_THRESHOLD,
    compute_kl_divergence,
    compute_psi,
    evaluate_drift,
)

RNG = np.random.default_rng(42)


def baseline():
    return RNG.normal(loc=0.5, scale=0.1, size=1000)


def no_drift():
    return RNG.normal(loc=0.5, scale=0.1, size=1000)


def moderate_drift():
    return RNG.normal(loc=0.6, scale=0.15, size=1000)


def severe_drift():
    return RNG.normal(loc=0.9, scale=0.3, size=1000)


class TestComputePSI:
    def test_no_drift_below_warning(self):
        psi = compute_psi(baseline(), no_drift())
        assert psi < 0.10, f"Expected PSI < 0.10 for no-drift scenario, got {psi}"

    def test_severe_drift_above_halt_threshold(self):
        psi = compute_psi(baseline(), severe_drift())
        assert psi >= PSI_HALT_THRESHOLD, f"Expected PSI >= {PSI_HALT_THRESHOLD}, got {psi}"

    def test_returns_float(self):
        assert isinstance(compute_psi(baseline(), no_drift()), float)


class TestComputeKLDivergence:
    def test_no_drift_below_warning(self):
        kl = compute_kl_divergence(baseline(), no_drift())
        assert kl < 0.05, f"Expected KL < 0.05 for no-drift scenario, got {kl}"

    def test_severe_drift_above_halt_threshold(self):
        kl = compute_kl_divergence(baseline(), severe_drift())
        assert kl >= KL_HALT_THRESHOLD, f"Expected KL >= {KL_HALT_THRESHOLD}, got {kl}"

    def test_returns_float(self):
        assert isinstance(compute_kl_divergence(baseline(), no_drift()), float)


class TestEvaluateDrift:
    def test_no_drift_returns_ok_no_trigger(self):
        result = evaluate_drift("twn-test", baseline(), no_drift())
        assert result.status == "OK"
        assert result.trigger_fired is False

    def test_severe_drift_returns_halt_and_fires_trigger(self):
        result = evaluate_drift("twn-test", baseline(), severe_drift())
        assert result.status == "HALT"
        assert result.trigger_fired is True
        assert result.trigger_id == "AT-004"

    def test_result_contains_twin_id(self):
        result = evaluate_drift("twn-001", baseline(), no_drift())
        assert result.twin_id == "twn-001"

    def test_result_has_audit_event_id(self):
        result = evaluate_drift("twn-001", baseline(), no_drift())
        assert result.audit_event_id is not None
        assert len(result.audit_event_id) > 0


class TestOutOfRangeProduction:
    """Production values beyond the baseline range must count toward drift, not vanish."""

    @pytest.mark.parametrize("loc", [2.0, 10.0, -5.0])
    def test_disjoint_distribution_kl_is_finite_and_halts(self, loc):
        rng = np.random.default_rng(7)
        base = rng.normal(0.5, 0.1, 1000)
        prod = rng.normal(loc, 0.1, 1000)
        kl = compute_kl_divergence(base, prod)
        assert math.isfinite(kl), f"KL must be finite, got {kl}"
        assert kl >= KL_HALT_THRESHOLD

    @pytest.mark.parametrize("loc", [2.0, 10.0, -5.0])
    def test_disjoint_distribution_psi_halts(self, loc):
        rng = np.random.default_rng(7)
        base = rng.normal(0.5, 0.1, 1000)
        prod = rng.normal(loc, 0.1, 1000)
        assert compute_psi(base, prod) >= PSI_HALT_THRESHOLD

    def test_partial_tail_mass_is_counted(self):
        # 30% of production sits above the baseline max. Before the fix that mass
        # was silently discarded by np.histogram.
        rng = np.random.default_rng(7)
        base = rng.uniform(0.0, 1.0, 5000)
        prod = np.concatenate([rng.uniform(0.0, 1.0, 3500), np.full(1500, 5.0)])
        assert compute_kl_divergence(base, prod) >= KL_HALT_THRESHOLD
        assert compute_psi(base, prod) >= PSI_HALT_THRESHOLD


class TestFailClosedInputs:
    """Malformed inputs to the drift check must suspend the twin, not report OK."""

    @pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
    def test_non_finite_production_values_halt(self, bad):
        prod = no_drift()
        prod[10] = bad
        result = evaluate_drift("twn-test", baseline(), prod)
        assert result.status == "HALT"
        assert result.trigger_fired is True
        assert result.details["reason"] == "invalid_input"

    def test_non_finite_baseline_values_halt(self):
        base = baseline()
        base[0] = math.nan
        result = evaluate_drift("twn-test", base, no_drift())
        assert result.status == "HALT"
        assert result.trigger_fired is True

    @pytest.mark.parametrize("which", ["baseline", "production"])
    def test_empty_input_halts(self, which):
        base = np.array([]) if which == "baseline" else baseline()
        prod = np.array([]) if which == "production" else no_drift()
        result = evaluate_drift("twn-test", base, prod)
        assert result.status == "HALT"
        assert result.trigger_fired is True

    def test_constant_baseline_does_not_crash(self):
        result = evaluate_drift("twn-test", np.full(500, 0.5), np.full(500, 0.5))
        assert result.status == "OK"
        assert math.isfinite(result.psi) and math.isfinite(result.kl_divergence)


class TestDriftAuditOrdering:
    def test_audit_event_written_before_halt_trigger(self, caplog):
        with caplog.at_level(logging.INFO, logger="aksp.drift_detection"):
            result = evaluate_drift("twn-test", baseline(), severe_drift())
        events = [json.loads(r.getMessage()) for r in caplog.records]
        types = [e["event_type"] for e in events]
        assert types.index("DRIFT_CHECK") < types.index("KILL_SWITCH_TRIGGER")
        assert events[types.index("KILL_SWITCH_TRIGGER")]["audit_event_id"] == result.audit_event_id

    def test_audit_trail_ordering_and_suspend_request(self, killswitch):
        evaluate_drift("twn-test", baseline(), severe_drift())
        types = killswitch.audit_types()
        assert types.index("DRIFT_CHECK") < types.index("KILL_SWITCH_TRIGGER")
        assert types.index("KILL_SWITCH_TRIGGER") < types.index("KILL_SWITCH_HALT")
        sent = killswitch.adapter.requests
        assert len(sent) == 1
        assert sent[0].action == "suspend_twin_inference"
        assert (sent[0].target_type, sent[0].target_id) == ("twin", "twn-test")

    def test_no_drift_sends_no_halt(self, killswitch):
        evaluate_drift("twn-test", baseline(), no_drift())
        assert killswitch.adapter.requests == []


class TestWarningBand:
    def test_moderate_shift_warns_without_halting(self, warning_distributions):
        base, prod = warning_distributions
        result = evaluate_drift("twn-test", base, prod)
        assert result.status == "WARNING"
        assert result.trigger_fired is False
