"""
AI Kill Switch Protocol — Halt Execution
The Faulkner Group | Version 1.1.0
Policy: protocol/killswitch-policy.yaml (halt_execution, halt_sla, notification_requirements)

Turns a fired trigger into an actual halt, in a fixed order:

  1. Audit KILL_SWITCH_TRIGGER        (before any downstream action)
  2. Execute the halt via the adapter (retries with short backoff)
  3. Audit KILL_SWITCH_HALT or KILL_SWITCH_HALT_FAILED (with timing vs SLA)
  4. Dispatch alerts for the tier; a failed halt escalates to Tier 2 so a
     human steps in

Adapters are pluggable so the framework doesn't depend on one orchestration
stack. HttpHaltAdapter (a webhook on the client's orchestration layer) is the
default. With no adapter configured, every halt counts as failed and escalates:
an unconfigured kill switch is never silent.

If the audit store itself is unavailable, the halt still proceeds (patient
safety outranks the record) and the alert is escalated with audit_failed=true.
"""

import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

import requests
from pydantic import BaseModel, Field

from integrations import alert_dispatcher
from integrations.audit_log import AuditEvent, audit

logger = logging.getLogger("aksp.halt")

HALT_SLA_MS = {0: 500, 1: 5000, 2: 30000, 3: 15 * 60 * 1000}  # killswitch-policy.yaml halt_sla
ESCALATION_TIER_ON_FAILURE = 2


class HaltRequest(BaseModel):
    """What the orchestration layer receives. Pseudonymized IDs only."""

    halt_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    trigger_id: str
    action: str
    target_type: Literal["agent", "twin", "stream"]
    target_id: str
    tier: int = 0
    reason: str
    source_audit_event_id: str | None = None
    security_alert: bool = False  # AT-006: also notify the CSO / SIEM security category
    requested_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class HaltResult(BaseModel):
    halt_id: str
    success: bool
    adapter: str
    attempts: int
    elapsed_ms: float
    sla_ms: int
    sla_met: bool
    escalated_tier: int | None = None
    audit_ok: bool = True
    error: str | None = None


class HaltError(RuntimeError):
    """The adapter could not confirm the halt."""


class HaltAdapter(Protocol):
    name: str

    def execute(self, request: HaltRequest) -> None:
        """Perform the halt or raise HaltError."""


class HttpHaltAdapter:
    """POSTs the HaltRequest as JSON to the client's orchestration halt endpoint."""

    name = "http_webhook"

    def __init__(self, url: str, token: str | None = None, timeout_sec: float = 2.0) -> None:
        if urlparse(url).scheme != "https":
            raise ValueError("ORCHESTRATION_HALT_URL must be an https:// URL")
        self.url = url
        self.token = token
        self.timeout_sec = timeout_sec

    def execute(self, request: HaltRequest) -> None:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            r = requests.post(
                self.url,
                json=request.model_dump(mode="json"),
                headers=headers,
                timeout=self.timeout_sec,
            )
        except requests.RequestException as exc:
            raise HaltError(type(exc).__name__) from None
        if not 200 <= r.status_code < 300:
            raise HaltError(f"HTTP {r.status_code}")


class UnconfiguredHaltAdapter:
    """Used when no halt endpoint is configured: every halt fails and escalates."""

    name = "unconfigured"

    def execute(self, request: HaltRequest) -> None:
        raise HaltError("no halt adapter configured (set ORCHESTRATION_HALT_URL)")


Dispatcher = Callable[..., dict[str, Any]]


class HaltEngine:
    def __init__(
        self,
        adapter: HaltAdapter,
        dispatcher: Dispatcher = alert_dispatcher.dispatch_halt_alert,
        max_attempts: int = 3,
        backoff_sec: float = 0.05,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.adapter = adapter
        self.dispatcher = dispatcher
        self.max_attempts = max_attempts
        self.backoff_sec = backoff_sec
        self.sleep = sleep

    def _audit(self, request: HaltRequest, event_type: str, details: dict[str, Any]) -> bool:
        try:
            audit(
                AuditEvent(
                    event_type=event_type,
                    agent_or_twin_id=request.target_id,
                    trigger_id=request.trigger_id,
                    tier=request.tier,
                    system_component="halt-engine",
                    details={"halt_id": request.halt_id, **details},
                )
            )
            return True
        except Exception as exc:  # noqa: BLE001 — the halt must proceed regardless
            logger.critical(
                json.dumps(
                    {
                        "event_type": "AUDIT_WRITE_FAILED",
                        "halt_id": request.halt_id,
                        "audit_event_type": event_type,
                        "error_type": type(exc).__name__,
                    }
                )
            )
            return False

    def halt(self, request: HaltRequest) -> HaltResult:
        audit_ok = self._audit(
            request,
            "KILL_SWITCH_TRIGGER",
            {
                "action": request.action,
                "target_type": request.target_type,
                "reason": request.reason,
                "source_audit_event_id": request.source_audit_event_id,
            },
        )

        start = time.monotonic()
        attempts, error = 0, None
        for attempt in range(1, self.max_attempts + 1):
            attempts = attempt
            try:
                self.adapter.execute(request)
                error = None
                break
            except HaltError as exc:
                error = str(exc)
                if attempt < self.max_attempts:
                    self.sleep(self.backoff_sec * attempt)
        elapsed_ms = round((time.monotonic() - start) * 1000, 1)
        success = error is None
        sla_ms = HALT_SLA_MS.get(request.tier, HALT_SLA_MS[0])

        escalate = not success or not audit_ok
        alert_tier = max(request.tier, ESCALATION_TIER_ON_FAILURE) if escalate else request.tier

        audit_ok = (
            self._audit(
                request,
                "KILL_SWITCH_HALT" if success else "KILL_SWITCH_HALT_FAILED",
                {
                    "action": request.action,
                    "adapter": self.adapter.name,
                    "attempts": attempts,
                    "halt_elapsed_ms": elapsed_ms,
                    "halt_sla_ms": sla_ms,
                    "sla_met": success and elapsed_ms <= sla_ms,
                    "error": error,
                    "escalated_tier": alert_tier if escalate else None,
                },
            )
            and audit_ok
        )
        if not audit_ok:
            alert_tier = max(request.tier, ESCALATION_TIER_ON_FAILURE)
            escalate = True

        result = HaltResult(
            halt_id=request.halt_id,
            success=success,
            adapter=self.adapter.name,
            attempts=attempts,
            elapsed_ms=elapsed_ms,
            sla_ms=sla_ms,
            sla_met=success and elapsed_ms <= sla_ms,
            escalated_tier=alert_tier if escalate else None,
            audit_ok=audit_ok,
            error=error,
        )

        reason = request.reason
        if not success:
            reason = f"HALT FAILED ({error}); human action required. {reason}"
        elif not audit_ok:
            reason = f"AUDIT WRITE FAILED; halt executed. {reason}"
        alert_kwargs: dict[str, Any] = {
            "tier": alert_tier,
            "agent_or_twin_id": request.target_id,
            "trigger_id": request.trigger_id,
            "halt_reason": reason,
            "audit_event_id": request.source_audit_event_id,
        }
        if request.security_alert:
            alert_kwargs["security"] = True
        try:
            self.dispatcher(**alert_kwargs)
        except Exception as exc:  # noqa: BLE001 — alerting failure must not mask the halt
            logger.critical(
                json.dumps(
                    {
                        "event_type": "ALERT_DISPATCH_ERROR",
                        "halt_id": request.halt_id,
                        "error_type": type(exc).__name__,
                    }
                )
            )
        return result


# ---------------------------------------------------------------------------
# Process-wide default (configured from environment; replaceable in tests)
# ---------------------------------------------------------------------------
_default: HaltEngine | None = None


def get_halt_engine() -> HaltEngine:
    global _default
    if _default is None:
        url = os.environ.get("ORCHESTRATION_HALT_URL", "")
        adapter: HaltAdapter = (
            HttpHaltAdapter(url, token=os.environ.get("ORCHESTRATION_HALT_TOKEN") or None)
            if url
            else UnconfiguredHaltAdapter()
        )
        _default = HaltEngine(adapter)
    return _default


def set_halt_engine(engine: HaltEngine | None) -> None:
    global _default
    _default = engine


def request_halt(request: HaltRequest) -> HaltResult:
    return get_halt_engine().halt(request)
