"""
AI Kill Switch Protocol — Alert Dispatcher
The Faulkner Group | Version 1.0.0 | 2026-04-06
Compliance: HIPAA 45 CFR 164.312(b), FDA 21 CFR Part 11

Routes kill switch halt events to the appropriate notification channels
(PagerDuty, SMS, Email, SIEM/Syslog) based on escalation tier.
All dispatches are audit logged.
"""

import json
import logging
import os
import uuid
from datetime import datetime, UTC
from enum import IntEnum
from typing import Any

import requests

from integrations.audit_log import AuditEvent, audit

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("aksp.alert_dispatcher")

# ---------------------------------------------------------------------------
# Config — from environment
# ---------------------------------------------------------------------------
PAGERDUTY_ROUTING_KEY = os.environ.get("PAGERDUTY_ROUTING_KEY", "")
SIEM_SYSLOG_ENDPOINT = os.environ.get("SIEM_SYSLOG_ENDPOINT", "")
EMAIL_API_ENDPOINT = os.environ.get("EMAIL_API_ENDPOINT", "")
SMS_API_ENDPOINT = os.environ.get("SMS_API_ENDPOINT", "")

CMIO_EMAIL = os.environ.get("CMIO_EMAIL", "")
CMIO_PHONE = os.environ.get("CMIO_PHONE", "")
CIO_EMAIL = os.environ.get("CIO_EMAIL", "")
CIO_PHONE = os.environ.get("CIO_PHONE", "")
LEGAL_EMAIL = os.environ.get("LEGAL_EMAIL", "")
CSO_EMAIL = os.environ.get("CSO_EMAIL", "")
CSO_PHONE = os.environ.get("CSO_PHONE", "")
EHR_LIAISON_EMAIL = os.environ.get("EHR_LIAISON_EMAIL", "")


class Tier(IntEnum):
    ZERO = 0
    ONE = 1
    TWO = 2
    THREE = 3


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------
def dispatch_halt_alert(
    tier: int,
    agent_or_twin_id: str,
    trigger_id: str,
    halt_reason: str,
    audit_event_id: str | None = None,
    security: bool = False,
) -> dict[str, Any]:
    """
    Dispatch halt alerts per notification requirements in killswitch-policy.yaml.
    security=True (AT-006) adds the on_security_trigger recipients: CSO and the
    SIEM security category. Returns dict of dispatch results by channel.
    """
    if audit_event_id is None:
        audit_event_id = str(uuid.uuid4())

    event_ts = datetime.now(UTC).isoformat()
    results: dict[str, Any] = {}

    # Tier 0, 1, 2, 3 — always notify on-call clinician via PagerDuty
    results["pagerduty"] = _send_pagerduty(
        summary=f"[AKSP Tier {tier}] Kill Switch: {agent_or_twin_id}",
        details={
            "trigger_id": trigger_id,
            "reason": halt_reason,
            "audit_event_id": audit_event_id,
        },
        severity="critical" if tier >= 2 else "warning",
    )

    # Tier 0+ — SIEM syslog within 30 seconds
    results["siem"] = _send_siem(
        {
            "event_type": "KILL_SWITCH_HALT",
            "category": "security" if security else "clinical_safety",
            "tier": tier,
            "agent_or_twin_id": agent_or_twin_id,
            "trigger_id": trigger_id,
            "halt_reason": halt_reason,
            "audit_event_id": audit_event_id,
            "timestamp": event_ts,
        }
    )

    # Tier 0+ — CMIO SMS + email within 5 minutes
    results["cmio_sms"] = _send_sms(
        "cmio",
        CMIO_PHONE,
        f"[AKSP T{tier}] Kill Switch fired: {agent_or_twin_id}. Trigger: {trigger_id}.",
    )
    results["cmio_email"] = _send_email(
        "cmio",
        to=CMIO_EMAIL,
        subject=f"[AKSP Tier {tier}] Kill Switch Event — {agent_or_twin_id}",
        body=f"Trigger: {trigger_id}\nReason: {halt_reason}\nAudit ID: {audit_event_id}",
    )

    # Security triggers (AT-006) — CSO SMS + email within 5 minutes
    if security:
        results["cso_sms"] = _send_sms(
            "cso", CSO_PHONE, f"[AKSP SECURITY T{tier}] Agent halted: {agent_or_twin_id}."
        )
        results["cso_email"] = _send_email(
            "cso",
            to=CSO_EMAIL,
            subject=f"[AKSP SECURITY Tier {tier}] Unauthorized agent action — {agent_or_twin_id}",
            body=f"Trigger: {trigger_id}\nReason: {halt_reason}\nAudit ID: {audit_event_id}",
        )

    # Tier 2+ — CIO, Legal, EHR Liaison
    if tier >= 2:
        results["cio_sms"] = _send_sms(
            "cio", CIO_PHONE, f"[AKSP T{tier}] Kill Switch: {agent_or_twin_id}."
        )
        results["cio_email"] = _send_email(
            "cio", CIO_EMAIL, f"[AKSP Tier {tier}] Kill Switch", f"Audit ID: {audit_event_id}"
        )
        results["legal_email"] = _send_email(
            "legal", LEGAL_EMAIL, f"[AKSP Tier {tier}] Legal Notice", f"Audit ID: {audit_event_id}"
        )
        results["ehr_liaison_email"] = _send_email(
            "ehr_liaison",
            EHR_LIAISON_EMAIL,
            f"[AKSP Tier {tier}] EHR Disconnect Notice",
            f"Audit ID: {audit_event_id}",
        )

    _audit_log(tier, agent_or_twin_id, trigger_id, audit_event_id, event_ts, results)
    return results


# ---------------------------------------------------------------------------
# Channel senders — replace stubs with real SDK calls in production
# ---------------------------------------------------------------------------
def _log_dispatch_failure(channel: str, recipient_role: str | None, exc: Exception) -> None:
    """
    Log a failed dispatch without contact details or exception text: request
    exceptions can echo the URL and payload, which may hold phone numbers,
    email addresses or routing keys.
    """
    logger.error(
        json.dumps(
            {
                "event_type": "ALERT_DISPATCH_FAILED",
                "channel": channel,
                "recipient_role": recipient_role,
                "error_type": type(exc).__name__,
            }
        )
    )


def _post(channel: str, recipient_role: str | None, url: str, payload: dict) -> str:
    try:
        r = requests.post(url, json=payload, timeout=5)
        return f"sent:{r.status_code}"
    except Exception as e:  # noqa: BLE001 — a failed channel must not stop the others
        _log_dispatch_failure(channel, recipient_role, e)
        return "failed"


def _send_pagerduty(summary: str, details: dict, severity: str = "warning") -> str:
    if not PAGERDUTY_ROUTING_KEY:
        return "skipped:not_configured"
    payload = {
        "routing_key": PAGERDUTY_ROUTING_KEY,
        "event_action": "trigger",
        "payload": {"summary": summary, "severity": severity, "custom_details": details},
    }
    return _post("pagerduty", "on_call", "https://events.pagerduty.com/v2/enqueue", payload)


def _send_siem(payload: dict) -> str:
    if not SIEM_SYSLOG_ENDPOINT:
        return "skipped:not_configured"
    return _post("siem", None, SIEM_SYSLOG_ENDPOINT, payload)


def _send_email(recipient_role: str, to: str, subject: str, body: str) -> str:
    if not EMAIL_API_ENDPOINT:
        return "skipped:not_configured"
    if not to:
        return "skipped:no_recipient"
    return _post(
        "email", recipient_role, EMAIL_API_ENDPOINT, {"to": to, "subject": subject, "body": body}
    )


def _send_sms(recipient_role: str, phone: str, message: str) -> str:
    if not SMS_API_ENDPOINT:
        return "skipped:not_configured"
    if not phone:
        return "skipped:no_recipient"
    return _post("sms", recipient_role, SMS_API_ENDPOINT, {"to": phone, "message": message})


def _audit_log(
    tier: int,
    agent_id: str,
    trigger_id: str,
    audit_event_id: str,
    ts: str,
    results: dict[str, Any],
) -> None:
    audit(
        AuditEvent(
            event_type="ALERT_DISPATCHED",
            timestamp=ts,
            agent_or_twin_id=agent_id,
            trigger_id=trigger_id,
            tier=tier,
            system_component="alert-dispatcher",
            details={"source_audit_event_id": audit_event_id, "dispatch_results": results},
        )
    )
    logger.info(
        json.dumps(
            {
                "audit_event_id": audit_event_id,
                "event_type": "ALERT_DISPATCHED",
                "tier": tier,
                "agent_or_twin_id": agent_id,
                "trigger_id": trigger_id,
                "timestamp": ts,
                "dispatch_results": results,
            }
        )
    )
