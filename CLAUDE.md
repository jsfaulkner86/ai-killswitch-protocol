# CLAUDE.md — AI Kill Switch Protocol

Operating instructions for AI coding assistants working in this repository.

---

## What This Repo Is

The **AI Kill Switch Protocol (AKSP)** is a governance and implementation framework for safely halting, suspending, or constraining AI agents and healthcare digital twins. It is used by The Faulkner Group to enforce clinical safety boundaries in women's health AI systems.

This repo contains:
- **Protocol specs** (`protocol/`) — YAML and Markdown defining kill switch policies, escalation tiers, override procedures, and reinstatement checklists
- **Python modules** (`integrations/`, `digital_twins/`) — Runnable implementations of IoT validation, FHIR sync, alert dispatch, and drift detection
- **Governance docs** (`governance/`) — Audit log schema, roles/permissions, data retention, incident response
- **Tests** (`tests/`) — pytest suite covering drift detection and IoT validation

---

## Architecture Overview

```
Trigger Signal (IoT / FHIR / Agent Behavior)
    │
    ▼
Kill Switch Evaluator
    ├── integrations/iot_validator.py       ← plausibility gate
    ├── digital_twins/drift_detection.py   ← PSI / KL divergence
    └── integrations/fhir_r4_client.py     ← FHIR sync validation
    │
    ▼
Escalation Tier (protocol/escalation-tiers.md)
    ├── AT-004: suspend_twin_inference
    └── AT-005: quarantine_stream_halt_dependent_agents
    │
    ▼
Alert Dispatcher (integrations/alert_dispatcher.py)
    │
    ▼
Governance Audit Log (governance/audit-log-schema.yaml)
```

---

## Code Standards

- Python 3.11+, async-first where I/O is involved
- Pydantic v2 for any new data models — replace `@dataclass` with Pydantic where schemas cross service boundaries
- Type hints on all functions
- No PHI in logs — `stream_id`, `twin_id`, and `patient_id` are pseudonymized identifiers only
- Structured JSON logging throughout (SIEM-ready)
- `pytest` for all tests — no test file without at least one assertion on the trigger-fired path

---

## PHI Rules

- `stream_id`, `twin_id`, `patient_id` are **pseudonymized identifiers** — never log actual patient names, MRNs, or DOBs
- Audit log events are append-only — no mutation or deletion of logged events
- All FHIR calls must use Bearer tokens over TLS — never plain HTTP
- Kill switch halt events must be written to the audit log **before** any downstream action fires

---

## Trigger IDs Quick Reference

Source of truth: `protocol/killswitch-policy.yaml` (`trigger_conditions.automated_triggers`). Watchdog wiring: `agents/watchdog.yaml`. Manual triggers `MT-001`–`MT-004` are in the same policy file.

| Trigger | Name | Action | Tier | Code | Status |
|---|---|---|---|---|---|
| `AT-001` | Confidence threshold breach | `immediate_halt` | 0 | — (threshold in `agents/confidence-threshold.yaml`) | Not implemented |
| `AT-002` | Hallucination / clinical implausibility | `immediate_halt` | 0 | — | Not implemented |
| `AT-003` | FHIR sync validation failure, consecutive cycles | `suspend_twin_updates` | 0 | `integrations/fhir_r4_client.py` (`validate_sync`) | Partial: fires on a single failed cycle; no consecutive-cycle counter |
| `AT-004` | Model drift (PSI or KL divergence) | `suspend_twin_inference` | 0 | `digital_twins/drift_detection.py` | Implemented; halt call is a stub |
| `AT-005` | Physiologically impossible IoT values | `quarantine_stream_halt_dependent_agents` | 0 | `integrations/iot_validator.py` | Implemented per reading; "sustained" not yet defined; halt call is a stub |
| `AT-006` | Out-of-scope / unauthorized agent action | `immediate_halt_security_alert` | 0 | — | Not implemented |
| `AT-007` | Latency SLA breach (>5000 ms, 3 consecutive) | `graceful_halt` | 1 | — | Not implemented |
| `AT-008` | Runaway loop (>50 iterations) | `immediate_halt` | 0 | — | Not implemented |

**Open spec conflict, AT-003 threshold:** the policy says "fails validation for >2 consecutive cycles" with `threshold: 2`. `digital_twins/fhir-sync-validation.yaml` and the README say 2 consecutive failures. Resolve this in the policy file before implementing the counter.

---

## Common Commands

```bash
make install     # install all dependencies
make test        # run pytest suite (offline; sandbox tests excluded)
make sandbox     # opt-in integration tests vs public SMART/FHIR sandboxes (network)
make lint        # ruff check
make format      # black format
make validate    # run IoT validator example
make drift       # run drift detection example
```

---

## Related Repos (Healthcare Agent Portfolio)

Sibling repos that share this repo's standards (CI, issue forms, scrub check, CONTRIBUTING):

- [`ehr-mcp`](https://github.com/jsfaulkner86/ehr-mcp) — FHIR R4 MCP server and shared EHR data layer
- [`world-multi-agent-system-for-healthcare`](https://github.com/jsfaulkner86/world-multi-agent-system-for-healthcare) — multi-agent coordination
- [`healthcare-compliance-guardrail`](https://github.com/jsfaulkner86/healthcare-compliance-guardrail)
- [`clinical-triage-agent`](https://github.com/jsfaulkner86/clinical-triage-agent)
- [`pph-risk-scoring-agent`](https://github.com/jsfaulkner86/pph-risk-scoring-agent)

---

## Never Do

- Do not log PHI fields (name, MRN, DOB, diagnosis) — use pseudonymized IDs only
- Do not remove or alter the `_audit_log()` call sequence — audit must fire before halt
- Do not change trigger IDs (`AT-001` through `AT-008`) without updating `protocol/killswitch-policy.yaml` first
- Do not add new plausibility rules to `iot_validator.py` without a matching test in `tests/test_iot_validator.py`
- Do not mock the audit log in production — only mock in tests
- Do not commit `.scrub-terms` or any client name — `tools/scrub_check.py` enforces this
