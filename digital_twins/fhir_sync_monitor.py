"""
AI Kill Switch Protocol — FHIR Sync Monitor (AT-003)
The Faulkner Group | Version 1.1.0
Policy: protocol/killswitch-policy.yaml AT-003; digital_twins/fhir-sync-validation.yaml

Counts consecutive failed FHIR sync cycles per digital twin. When a twin
reaches AT003_CONSECUTIVE_FAILURES in a row, AT-003 fires once:
suspend_twin_updates. The twin then stays suspended (later cycles are recorded
but don't re-fire) until reinstate() is called after manual validation and
watchdog clearance (fhir-sync-validation.yaml resume_condition).

A successful cycle resets the counter. State is in-process; run one monitor
per twin feed, or back it with shared storage if several workers feed one twin.
"""

import threading
from typing import Any

from pydantic import BaseModel

from integrations.audit_log import AuditEvent, audit
from integrations.fhir_r4_client import validate_sync
from integrations.halt import HaltRequest, request_halt

TRIGGER_ID = "AT-003"
ACTION = "suspend_twin_updates"
# Must equal protocol/killswitch-policy.yaml AT-003 threshold (enforced by tests/test_policy_sync.py).
AT003_CONSECUTIVE_FAILURES = 2


class SyncCycleResult(BaseModel):
    twin_id: str
    resource_type: str
    cycle_failed: bool
    violations: list[str]
    consecutive_failures: int
    trigger_fired: bool
    suspended: bool
    audit_event_id: str


class FhirSyncMonitor:
    def __init__(self, threshold: int = AT003_CONSECUTIVE_FAILURES) -> None:
        if threshold < 1:
            raise ValueError("threshold must be at least 1")
        self.threshold = threshold
        self._failures: dict[str, int] = {}
        self._suspended: set[str] = set()
        self._lock = threading.Lock()

    def is_suspended(self, twin_id: str) -> bool:
        return twin_id in self._suspended

    def record_cycle(
        self, twin_id: str, resource_type: str, resources: list[dict[str, Any]]
    ) -> SyncCycleResult:
        check = validate_sync(resource_type, resources)
        with self._lock:
            if check["cycle_failed"]:
                self._failures[twin_id] = self._failures.get(twin_id, 0) + 1
            else:
                self._failures[twin_id] = 0
            count = self._failures[twin_id]
            fire = (
                check["cycle_failed"] and count >= self.threshold and twin_id not in self._suspended
            )
            if fire:
                self._suspended.add(twin_id)
            suspended = twin_id in self._suspended

        event = AuditEvent(
            event_type="FHIR_SYNC_VALIDATION",
            agent_or_twin_id=twin_id,
            trigger_id=TRIGGER_ID if fire else None,
            tier=0 if fire else None,
            system_component="fhir-sync-monitor",
            details={
                "resource_type": resource_type,
                "resource_count": len(resources),
                "cycle_failed": check["cycle_failed"],
                "violations": check["violations"],
                "consecutive_failures": count,
                "threshold": self.threshold,
                "trigger_fired": fire,
                "suspended": suspended,
            },
        )
        audit(event)

        if fire:
            request_halt(
                HaltRequest(
                    trigger_id=TRIGGER_ID,
                    action=ACTION,
                    target_type="twin",
                    target_id=twin_id,
                    tier=0,
                    reason=f"FHIR sync failed {count} consecutive cycles ({resource_type})",
                    source_audit_event_id=event.audit_event_id,
                )
            )

        return SyncCycleResult(
            twin_id=twin_id,
            resource_type=resource_type,
            cycle_failed=check["cycle_failed"],
            violations=check["violations"],
            consecutive_failures=count,
            trigger_fired=fire,
            suspended=suspended,
            audit_event_id=event.audit_event_id,
        )

    def reinstate(self, twin_id: str, approved_by_role: str) -> None:
        """Clear suspension after manual validation pass + watchdog clearance."""
        with self._lock:
            self._suspended.discard(twin_id)
            self._failures[twin_id] = 0
        audit(
            AuditEvent(
                event_type="REINSTATEMENT_COMPLETED",
                agent_or_twin_id=twin_id,
                trigger_id=TRIGGER_ID,
                system_component="fhir-sync-monitor",
                details={"approved_by_role": approved_by_role},
            )
        )
