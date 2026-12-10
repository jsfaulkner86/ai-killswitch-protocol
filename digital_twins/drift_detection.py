"""
AI Kill Switch Protocol — Digital Twin Drift Detection
The Faulkner Group | Version 1.0.0 | 2026-04-06
Compliance: FDA 21 CFR Part 11, ISO 13485:2016

Monitors production digital twin outputs for statistical drift relative to
baseline. Triggers AT-004 (suspend_twin_inference) when PSI or KL divergence
exceeds defined thresholds.
"""

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, UTC
from typing import Any

import numpy as np

from integrations.audit_log import AuditEvent, audit
from integrations.halt import HaltRequest, request_halt

# ---------------------------------------------------------------------------
# Logging — structured JSON for SIEM ingestion
# ---------------------------------------------------------------------------
LOG_FORMAT = '{"timestamp": "%(asctime)s", "level": "%(levelname)s", "message": %(message)s}'
logger = logging.getLogger("aksp.drift_detection")


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------
PSI_WARNING_THRESHOLD = 0.10  # Yellow — increased monitoring
PSI_HALT_THRESHOLD = 0.20  # Red — trigger AT-004

KL_WARNING_THRESHOLD = 0.05
KL_HALT_THRESHOLD = 0.10


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------
@dataclass
class DriftResult:
    twin_id: str
    check_timestamp: str
    psi: float | None  # None when inputs were invalid and the check could not run
    kl_divergence: float | None
    status: str  # OK | WARNING | HALT
    trigger_fired: bool
    trigger_id: str = "AT-004"
    audit_event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    details: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Core functions
# ---------------------------------------------------------------------------
_EPSILON = 1e-8


def _bucket_proportions(
    baseline: np.ndarray, production: np.ndarray, buckets: int
) -> tuple[np.ndarray, np.ndarray]:
    """
    Bin both samples on baseline-derived edges with open-ended outer buckets.

    The first and last buckets extend to -inf / +inf so production values outside
    the baseline range land in a tail bucket and count toward drift. (Plain
    np.histogram on baseline edges silently drops them.)
    """
    edges = np.histogram_bin_edges(baseline, bins=buckets)
    interior = edges[1:-1]
    base_counts = np.bincount(np.searchsorted(interior, baseline, side="right"), minlength=buckets)
    prod_counts = np.bincount(
        np.searchsorted(interior, production, side="right"), minlength=buckets
    )
    p = (base_counts + _EPSILON) / (base_counts + _EPSILON).sum()
    q = (prod_counts + _EPSILON) / (prod_counts + _EPSILON).sum()
    return p, q


def _invalid_input_reason(baseline: np.ndarray, production: np.ndarray) -> str | None:
    for name, arr in (("baseline", baseline), ("production", production)):
        if arr.size == 0:
            return f"{name} sample is empty"
        if not np.all(np.isfinite(arr)):
            return f"{name} sample contains non-finite values"
    return None


def compute_psi(baseline: np.ndarray, production: np.ndarray, buckets: int = 10) -> float:
    """
    Population Stability Index.
    PSI < 0.10: no drift  |  0.10–0.20: moderate  |  > 0.20: significant drift
    Inputs must be non-empty and finite (evaluate_drift enforces this).
    """
    p, q = _bucket_proportions(np.asarray(baseline), np.asarray(production), buckets)
    psi = float(np.sum((q - p) * np.log(q / p)))
    return round(psi, 6)


def compute_kl_divergence(baseline: np.ndarray, production: np.ndarray, buckets: int = 10) -> float:
    """
    KL Divergence (relative entropy) D(baseline || production). Measures how much
    the production distribution diverges from baseline.
    Inputs must be non-empty and finite (evaluate_drift enforces this).
    """
    p, q = _bucket_proportions(np.asarray(baseline), np.asarray(production), buckets)
    kl = float(np.sum(p * np.log(p / q)))
    return round(kl, 6)


def evaluate_drift(twin_id: str, baseline: np.ndarray, production: np.ndarray) -> DriftResult:
    """
    Evaluate drift for a digital twin. Returns DriftResult with status and
    whether AT-004 halt trigger should fire.

    Fails closed: empty or non-finite inputs mean drift cannot be measured, so
    the twin is suspended (HALT) rather than reported OK.
    """
    baseline = np.asarray(baseline, dtype=float)
    production = np.asarray(production, dtype=float)
    details: dict[str, Any] = {
        "psi_halt_threshold": PSI_HALT_THRESHOLD,
        "kl_halt_threshold": KL_HALT_THRESHOLD,
    }

    invalid = _invalid_input_reason(baseline, production)
    psi: float | None
    kl: float | None
    if invalid:
        psi, kl = None, None
        status, trigger_fired = "HALT", True
        details.update({"reason": "invalid_input", "message": invalid})
    else:
        psi = compute_psi(baseline, production)
        kl = compute_kl_divergence(baseline, production)
        status, trigger_fired = _classify(psi, kl)

    result = DriftResult(
        twin_id=twin_id,
        check_timestamp=datetime.now(UTC).isoformat(),
        psi=psi,
        kl_divergence=kl,
        status=status,
        trigger_fired=trigger_fired,
        details=details,
    )

    _log_drift_event(result)

    if trigger_fired:
        _fire_halt_trigger(result)

    return result


def _classify(psi: float, kl: float) -> tuple[str, bool]:
    if psi >= PSI_HALT_THRESHOLD or kl >= KL_HALT_THRESHOLD:
        return "HALT", True
    if psi >= PSI_WARNING_THRESHOLD or kl >= KL_WARNING_THRESHOLD:
        return "WARNING", False
    return "OK", False


def _log_drift_event(result: DriftResult) -> None:
    """Record the drift check in the tamper-evident audit log, then the module log."""
    audit(
        AuditEvent(
            audit_event_id=result.audit_event_id,
            event_type="DRIFT_CHECK",
            timestamp=result.check_timestamp,
            agent_or_twin_id=result.twin_id,
            trigger_id=result.trigger_id if result.trigger_fired else None,
            tier=0 if result.trigger_fired else None,
            system_component="drift-detection",
            details={
                "psi": result.psi,
                "kl_divergence": result.kl_divergence,
                "status": result.status,
                "trigger_fired": result.trigger_fired,
                **result.details,
            },
        )
    )
    payload = {
        "audit_event_id": result.audit_event_id,
        "event_type": "DRIFT_CHECK",
        "twin_id": result.twin_id,
        "timestamp": result.check_timestamp,
        "psi": result.psi,
        "kl_divergence": result.kl_divergence,
        "status": result.status,
        "trigger_fired": result.trigger_fired,
        "details": result.details,
    }
    logger.info(json.dumps(payload))


def _fire_halt_trigger(result: DriftResult) -> None:
    """Fire AT-004: suspend twin inference via the configured halt adapter."""
    logger.warning(
        json.dumps(
            {
                "event_type": "KILL_SWITCH_TRIGGER",
                "trigger_id": result.trigger_id,
                "twin_id": result.twin_id,
                "reason": result.details.get("message", "Model drift exceeded halt threshold"),
                "psi": result.psi,
                "kl_divergence": result.kl_divergence,
                "audit_event_id": result.audit_event_id,
                "timestamp": result.check_timestamp,
                "action": "suspend_twin_inference",
            }
        )
    )
    request_halt(
        HaltRequest(
            trigger_id=result.trigger_id,
            action="suspend_twin_inference",
            target_type="twin",
            target_id=result.twin_id,
            tier=0,
            reason=result.details.get("message", "Model drift exceeded halt threshold"),
            source_audit_event_id=result.audit_event_id,
        )
    )


# ---------------------------------------------------------------------------
# Example usage
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    rng = np.random.default_rng(42)
    baseline_data = rng.normal(loc=0.5, scale=0.1, size=1000)
    production_data = rng.normal(loc=0.7, scale=0.2, size=1000)  # Simulated drift

    result = evaluate_drift("twn-001", baseline_data, production_data)
    print(
        f"Twin: {result.twin_id} | PSI: {result.psi} | KL: {result.kl_divergence} | Status: {result.status}"
    )
