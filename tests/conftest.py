"""
pytest fixtures for the AI Kill Switch Protocol test suite.

Provides synthetic IoT readings and drift data — no live devices,
no PHI, no external calls required.
"""

import numpy as np
import pytest

# ---------------------------------------------------------------------------
# IoT / wearable stream fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def valid_reading():
    """A physiologically plausible wearable reading — should pass validation."""
    return {
        "heart_rate_bpm": 72,
        "spo2_percent": 98,
        "systolic_bp_mmhg": 118,
        "diastolic_bp_mmhg": 76,
        "temperature_fahrenheit": 98.6,
        "respiratory_rate_bpm": 16,
    }


@pytest.fixture
def implausible_reading():
    """A reading with implausible values — should trigger AT-005."""
    return {
        "heart_rate_bpm": 350,  # Way above 300 max
        "spo2_percent": 101,  # Above 100 max
        "temperature_fahrenheit": 75,  # Below 85 min
    }


@pytest.fixture
def partial_reading():
    """A reading with only known metrics — unknown keys should pass through."""
    return {
        "heart_rate_bpm": 80,
        "unknown_sensor_xyz": 999,  # Unknown — should not trigger violation
    }


@pytest.fixture
def non_numeric_reading():
    """A reading with a non-numeric value — should trigger violation."""
    return {
        "heart_rate_bpm": "fast",
    }


# ---------------------------------------------------------------------------
# Drift detection fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def rng():
    return np.random.default_rng(42)


@pytest.fixture
def stable_distributions(rng):
    """Baseline and production from same distribution — no drift."""
    baseline = rng.normal(loc=0.5, scale=0.1, size=1000)
    production = rng.normal(loc=0.5, scale=0.1, size=1000)
    return baseline, production


@pytest.fixture
def drifted_distributions(rng):
    """Baseline and production from shifted distributions — significant drift."""
    baseline = rng.normal(loc=0.5, scale=0.1, size=1000)
    production = rng.normal(loc=0.9, scale=0.3, size=1000)  # Large shift
    return baseline, production


@pytest.fixture
def warning_distributions(rng):
    """Moderate shift — should produce WARNING status, not HALT."""
    baseline = rng.normal(loc=0.5, scale=0.1, size=1000)
    # Mild shift: PSI ~0.16, KL ~0.08 — inside the WARNING band, below HALT.
    production = rng.normal(loc=0.54, scale=0.11, size=1000)
    return baseline, production


# ---------------------------------------------------------------------------
# Kill switch harness — applies to every test (autouse)
# ---------------------------------------------------------------------------
# Each test gets its own audit file and a fake orchestration layer, so no test
# writes ./logs, calls a real halt endpoint or sends a real alert.
import json as _json  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from pathlib import Path  # noqa: E402

from integrations import audit_log as _audit_log  # noqa: E402
from integrations import halt as _halt  # noqa: E402
from integrations import scope_guard as _scope_guard  # noqa: E402


class RecordingHaltAdapter:
    name = "recording"

    def __init__(self) -> None:
        self.requests: list[_halt.HaltRequest] = []
        self.fail_times = 0  # set > 0 to make the next N calls fail

    def execute(self, request: _halt.HaltRequest) -> None:
        self.requests.append(request)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise _halt.HaltError("simulated orchestration failure")


@dataclass
class KillSwitchHarness:
    audit_path: Path
    adapter: RecordingHaltAdapter
    engine: _halt.HaltEngine
    alerts: list[dict] = field(default_factory=list)

    def audit_records(self) -> list[dict]:
        if not self.audit_path.exists():
            return []
        return [_json.loads(line) for line in self.audit_path.read_text().splitlines() if line]

    def audit_types(self) -> list[str]:
        return [r["event_type"] for r in self.audit_records()]


@pytest.fixture(autouse=True)
def killswitch(tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    _audit_log.set_audit_log(_audit_log.AuditLog(audit_path))
    adapter = RecordingHaltAdapter()
    alerts: list[dict] = []

    def fake_dispatch(**kwargs):
        alerts.append(kwargs)
        return {}

    engine = _halt.HaltEngine(adapter, dispatcher=fake_dispatch, sleep=lambda _s: None)
    _halt.set_halt_engine(engine)
    yield KillSwitchHarness(audit_path, adapter, engine, alerts)
    _halt.set_halt_engine(None)
    _audit_log.set_audit_log(None)
    _scope_guard.set_scope_guard(None)
