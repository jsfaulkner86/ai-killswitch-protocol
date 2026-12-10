"""
AI Kill Switch Protocol — Agent Scope Guard (AT-006)
The Faulkner Group | Version 1.3.0
Policy: protocol/killswitch-policy.yaml AT-006; permissions in agents/agent-registry.yaml

A pre-action gate. Every agent action is checked here *before* it runs:

    decision = authorize("agt-001", "fhir.read:Observation")
    if not decision.allowed:
        return  # the action must not execute

Deny by default. An action is allowed only if it matches the agent's
allowed_actions and none of its prohibited_actions (prohibited wins). A denied
action fires AT-006: audit, immediate halt of the agent, security alert (CSO +
SIEM security category).

Fail closed:
- unregistered agent, non-ACTIVE agent, malformed request -> deny + AT-006
- registered agent with no permissions block -> empty allowlist -> deny + AT-006
- registry missing or unreadable -> every action denied (no halt; it's a
  configuration fault, not agent behaviour) and a CRITICAL log line

A halted agent that keeps attempting actions means the halt did not take
effect: the first such attempt re-issues the halt and escalates to Tier 2;
later attempts are denied and audited only.

PHI: decisions carry agent ID and action ("capability:ResourceType") only.
Never pass resource IDs, patient IDs or payload content as the action.

Required inputs (input completeness): an agent may declare in the registry the
data it must have before it acts (e.g. a sepsis score needs current vitals).
The data layer (ehr-mcp) checks them; when any is missing it marks the result
incomplete, the agent must abstain, and record_incomplete_inputs() writes an
INPUT_INCOMPLETE audit record. Missing inputs do not halt the agent: absent
data is not agent misbehaviour.
"""

import json
import logging
import os
import re
import threading
import uuid
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator

from integrations.audit_log import AuditEvent, audit
from integrations.halt import ESCALATION_TIER_ON_FAILURE, HaltRequest, request_halt

logger = logging.getLogger("aksp.scope_guard")

TRIGGER_ID = "AT-006"
ACTION = "immediate_halt_security_alert"
TIER = 0
DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parents[1] / "agents" / "agent-registry.yaml"

# "<capability>:<target>", e.g. "fhir.read:Observation". Kept strict so free text
# (which could carry PHI or log-injection content) is never accepted or logged.
_ACTION_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*:[A-Za-z0-9_]+$")
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_INPUT_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_LOINC_RE = re.compile(r"^[0-9]{1,7}-[0-9]$")

Reason = Literal[
    "allowed",
    "not_in_allowed_actions",
    "prohibited_action",
    "unregistered_agent",
    "agent_not_active",
    "malformed_request",
    "agent_halted",
    "registry_unavailable",
]


class RegistryError(Exception):
    """The agent registry could not be loaded."""


class ScopeViolation(PermissionError):
    """Raised by require() when an action is denied."""

    def __init__(self, decision: "ScopeDecision") -> None:
        super().__init__(f"{decision.agent_id}: {decision.reason}")
        self.decision = decision


class RequiredInput(BaseModel):
    """
    One input an agent must have before it acts. Either a whole resource section
    (resource only: the EHR must have answered the search) or an Observation by
    LOINC code, which must have a value and, with max_age_hours, be recent enough.
    """

    model_config = {"extra": "forbid"}

    id: str = Field(pattern=_INPUT_ID_RE.pattern)
    resource: str = Field(pattern=r"^[A-Z][A-Za-z]{1,63}$")
    loinc: str | None = Field(default=None, pattern=_LOINC_RE.pattern)
    max_age_hours: float | None = Field(default=None, gt=0)
    description: str | None = None

    @model_validator(mode="after")
    def _observation_needs_code(self) -> "RequiredInput":
        if self.resource == "Observation" and self.loinc is None:
            raise ValueError(f"required input {self.id}: Observation inputs need a loinc code")
        if self.resource != "Observation" and (self.loinc or self.max_age_hours):
            raise ValueError(
                f"required input {self.id}: loinc and max_age_hours are Observation-only"
            )
        return self


class AgentScope(BaseModel):
    agent_id: str
    status: str
    allowed_actions: list[str] = Field(default_factory=list)
    prohibited_actions: list[str] = Field(default_factory=list)
    required_inputs: list[RequiredInput] = Field(default_factory=list)


class ScopeDecision(BaseModel):
    agent_id: str
    action: str
    allowed: bool
    reason: Reason
    matched_rule: str | None = None
    trigger_fired: bool = False
    escalated: bool = False
    audit_event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
def load_registry(path: str | Path) -> dict[str, AgentScope]:
    """Parse agents/agent-registry.yaml into {agent_id: AgentScope}."""
    try:
        merged: dict[str, Any] = {}
        for doc in yaml.safe_load_all(Path(path).read_text()):
            if isinstance(doc, dict):
                merged.update(doc)
    except (OSError, yaml.YAMLError) as exc:
        raise RegistryError(f"{type(exc).__name__} reading agent registry") from exc

    scopes: dict[str, AgentScope] = {}
    for entry in merged.get("registered_agents") or []:
        perms = entry.get("permissions") or {}
        try:
            scope = AgentScope(
                agent_id=str(entry["agent_id"]),
                status=str(entry.get("status", "")),
                allowed_actions=list(perms.get("allowed_actions") or []),
                prohibited_actions=list(perms.get("prohibited_actions") or []),
                required_inputs=list(entry.get("required_inputs") or []),
            )
        except ValidationError as exc:
            # A malformed entry must not load half-checked: fail closed.
            raise RegistryError(
                f"invalid registry entry for agent {entry.get('agent_id')!s:.64}: "
                f"{exc.error_count()} validation error(s)"
            ) from exc
        ids = [r.id for r in scope.required_inputs]
        if len(ids) != len(set(ids)):
            raise RegistryError(f"duplicate required input id for agent {scope.agent_id}")
        if not scope.allowed_actions:
            logger.warning(
                json.dumps(
                    {
                        "event_type": "AGENT_WITHOUT_PERMISSIONS",
                        "agent_id": scope.agent_id,
                        "effect": "every action will be denied and fire AT-006",
                    }
                )
            )
        scopes[scope.agent_id] = scope
    return scopes


# ---------------------------------------------------------------------------
# Guard
# ---------------------------------------------------------------------------
class ScopeGuard:
    def __init__(
        self,
        registry: dict[str, AgentScope] | None,
        audit_allowed_actions: bool = False,
    ) -> None:
        # registry=None means it could not be loaded: deny everything.
        self._registry = registry
        self._audit_allowed = audit_allowed_actions
        self._lock = threading.Lock()
        self._halted: dict[str, bool] = {}  # agent_id -> halt already re-issued

    @classmethod
    def from_file(cls, path: str | Path, **kwargs: Any) -> "ScopeGuard":
        return cls(load_registry(path), **kwargs)

    def is_halted(self, agent_id: str) -> bool:
        with self._lock:
            return agent_id in self._halted

    def authorize(self, agent_id: str, action: str) -> ScopeDecision:
        """Check one action before it runs. Never raises; a denied action must not execute."""
        safe_agent = (
            agent_id if isinstance(agent_id, str) and _AGENT_ID_RE.match(agent_id) else None
        )
        safe_action = action if isinstance(action, str) and _ACTION_RE.match(action) else None
        logged_agent = safe_agent or "<invalid-agent-id>"
        logged_action = safe_action or "<malformed>"

        fire = False
        escalate = False
        rule: str | None = None

        with self._lock:
            if self._registry is None:
                reason: Reason = "registry_unavailable"
            elif safe_agent is None or safe_action is None:
                reason = "malformed_request"
            elif safe_agent in self._halted:
                reason = "agent_halted"
                if not self._halted[safe_agent]:
                    self._halted[safe_agent] = True
                    escalate = True
            else:
                reason, rule = self._evaluate(self._registry.get(safe_agent), safe_action)

            if reason not in ("allowed", "agent_halted", "registry_unavailable"):
                fire = True
                if safe_agent is not None:
                    self._halted[safe_agent] = False

        decision = ScopeDecision(
            agent_id=logged_agent,
            action=logged_action,
            allowed=reason == "allowed",
            reason=reason,
            matched_rule=rule,
            trigger_fired=fire,
            escalated=escalate,
        )

        # Audit before any downstream action (CLAUDE.md: audit fires before halt).
        self._record(decision)

        if fire or escalate:
            tier = ESCALATION_TIER_ON_FAILURE if escalate else TIER
            reason_text = (
                "Halted agent still attempting actions; halt did not take effect"
                if escalate
                else f"Unauthorized action denied ({reason}): {logged_action}"
            )
            request_halt(
                HaltRequest(
                    trigger_id=TRIGGER_ID,
                    action=ACTION,
                    target_type="agent",
                    target_id=logged_agent,
                    tier=tier,
                    reason=reason_text,
                    source_audit_event_id=decision.audit_event_id,
                    security_alert=True,
                )
            )
        return decision

    def permits(self, agent_id: str, action: str) -> bool:
        """
        Side-effect-free check: would authorize() allow this? No audit, no halt.
        For narrowing a request to what the agent may see (minimum necessary)
        before authorizing it. Never use it in place of authorize().
        """
        if not isinstance(agent_id, str) or not _AGENT_ID_RE.match(agent_id):
            return False
        if not isinstance(action, str) or not _ACTION_RE.match(action):
            return False
        with self._lock:
            if self._registry is None or agent_id in self._halted:
                return False
            reason, _ = self._evaluate(self._registry.get(agent_id), action)
        return reason == "allowed"

    def required_inputs(self, agent_id: str) -> list[dict[str, Any]]:
        """The inputs this agent must have before it acts ([] if none or unregistered)."""
        with self._lock:
            scope = (self._registry or {}).get(agent_id) if isinstance(agent_id, str) else None
        return [r.model_dump(exclude_none=True) for r in scope.required_inputs] if scope else []

    def record_incomplete_inputs(self, agent_id: str, missing: list[str]) -> str:
        """
        Audit that an agent's required inputs were missing, so it had to abstain.
        Only declared input IDs are recorded (no values, no patient data); any
        other entry is recorded as "undeclared". Returns the audit event ID.
        """
        safe_agent = (
            agent_id if isinstance(agent_id, str) and _AGENT_ID_RE.match(agent_id) else None
        )
        declared = {r["id"] for r in self.required_inputs(safe_agent)} if safe_agent else set()
        recorded = sorted({m if m in declared else "undeclared" for m in missing})
        event = AuditEvent(
            event_type="INPUT_INCOMPLETE",
            agent_or_twin_id=safe_agent or "<invalid-agent-id>",
            system_component="scope-guard",
            details={"missing_inputs": recorded, "effect": "agent_must_abstain"},
        )
        audit(event)
        logger.warning(
            json.dumps(
                {
                    "audit_event_id": event.audit_event_id,
                    "event_type": "INPUT_INCOMPLETE",
                    "agent_id": event.agent_or_twin_id,
                    "missing_inputs": recorded,
                }
            )
        )
        return event.audit_event_id

    def require(self, agent_id: str, action: str) -> ScopeDecision:
        """authorize(), raising ScopeViolation on deny. Convenient for agent runtimes."""
        decision = self.authorize(agent_id, action)
        if not decision.allowed:
            raise ScopeViolation(decision)
        return decision

    def reinstate(self, agent_id: str, approved_by_role: str) -> None:
        """Clear the halted state after the reinstatement checklist is complete."""
        with self._lock:
            self._halted.pop(agent_id, None)
        audit(
            AuditEvent(
                event_type="REINSTATEMENT_COMPLETED",
                agent_or_twin_id=agent_id,
                trigger_id=TRIGGER_ID,
                system_component="scope-guard",
                details={"approved_by_role": approved_by_role},
            )
        )

    @staticmethod
    def _evaluate(scope: AgentScope | None, action: str) -> tuple[Reason, str | None]:
        if scope is None:
            return "unregistered_agent", None
        if scope.status != "ACTIVE":
            return "agent_not_active", None
        for pattern in scope.prohibited_actions:
            if fnmatchcase(action, pattern):
                return "prohibited_action", pattern
        for pattern in scope.allowed_actions:
            if fnmatchcase(action, pattern):
                return "allowed", pattern
        return "not_in_allowed_actions", None

    def _record(self, d: ScopeDecision) -> None:
        details = {
            "action": d.action,
            "allowed": d.allowed,
            "reason": d.reason,
            "matched_rule": d.matched_rule,
            "trigger_fired": d.trigger_fired,
            "escalated": d.escalated,
        }
        if not d.allowed or self._audit_allowed:
            audit(
                AuditEvent(
                    audit_event_id=d.audit_event_id,
                    event_type="AGENT_SCOPE_CHECK",
                    timestamp=d.timestamp,
                    agent_or_twin_id=d.agent_id,
                    trigger_id=TRIGGER_ID if d.trigger_fired else None,
                    tier=TIER if d.trigger_fired else None,
                    system_component="scope-guard",
                    details=details,
                )
            )
        level = logging.INFO if d.allowed else logging.WARNING
        if d.reason == "registry_unavailable":
            level = logging.CRITICAL
        logger.log(
            level,
            json.dumps(
                {
                    "audit_event_id": d.audit_event_id,
                    "event_type": "AGENT_SCOPE_CHECK",
                    "agent_id": d.agent_id,
                    "timestamp": d.timestamp,
                    **details,
                }
            ),
        )


# ---------------------------------------------------------------------------
# Process-wide default
# ---------------------------------------------------------------------------
_default: ScopeGuard | None = None
_default_lock = threading.Lock()


def get_scope_guard() -> ScopeGuard:
    global _default
    with _default_lock:
        if _default is None:
            path = os.environ.get("AKSP_AGENT_REGISTRY_PATH", str(DEFAULT_REGISTRY_PATH))
            try:
                _default = ScopeGuard.from_file(path)
            except RegistryError as exc:
                logger.critical(
                    json.dumps({"event_type": "AGENT_REGISTRY_UNAVAILABLE", "error": str(exc)})
                )
                _default = ScopeGuard(None)
        return _default


def set_scope_guard(guard: ScopeGuard | None) -> None:
    global _default
    with _default_lock:
        _default = guard


def authorize(agent_id: str, action: str) -> ScopeDecision:
    return get_scope_guard().authorize(agent_id, action)


def require(agent_id: str, action: str) -> ScopeDecision:
    return get_scope_guard().require(agent_id, action)
