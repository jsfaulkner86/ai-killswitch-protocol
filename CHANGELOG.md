# Changelog

All notable changes to the AI Kill Switch Protocol will be documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning follows [Semantic Versioning](https://semver.org/).

---

## [Unreleased]

### Added — PPH agent registration
- `agt-004` PPH-Risk-Scorer in `agents/agent-registry.yaml`: reads Patient, Observation, Condition, MedicationRequest and Encounter; may raise an advisory and page; every FHIR write is prohibited (no blood product, uterotonic or lab orders). Required inputs: systolic BP and heart rate (1 hour), hemoglobin (24 hours).
- Registered as `PENDING_CLINICAL_SIGNOFF`: AT-006 denies every action, and `ehr-mcp` will not start for it, until the clinical liaison signs off and the status is set to `ACTIVE`. Time limits, confidence threshold and circuit breaker values are placeholders for that sign-off.
- Red-line tests for agt-004, run as if active, plus a test that it is denied while pending. The registry now states that only `ACTIVE` grants access.

### Added — input completeness (policy v1.3.0)
- Agents declare `required_inputs` in `agents/agent-registry.yaml`: an Observation by LOINC code with an optional maximum age, or a whole section. Malformed or duplicate entries fail the registry closed.
- `ScopeGuard.required_inputs()` and `ScopeGuard.record_incomplete_inputs()`; the latter writes an `INPUT_INCOMPLETE` audit event (declared input IDs only). Not a halt trigger.
- Policy section `input_completeness`: missing inputs are audited and the agent must abstain. Checked by `ehr-mcp` 0.3.0.
- agt-001 declares heart rate, respiratory rate, temperature and systolic BP; the maximum ages are placeholders pending clinical liaison sign-off.
- Use case 6a; use case 5 now notes per-agent token scopes in `ehr-mcp`.

### Added — documentation
- README and `docs/compliance-mapping.md` no longer present WORM storage as built in: the repo provides a tamper-evident hash chain, and WORM storage is a production deployment requirement.
- `docs/use-cases.md`: 16 industry use cases for reviewers, each with trigger, behaviour, notifications, evidence and implementation status (implemented, partial or specified).

### Added — AT-006 unauthorized agent action (policy v1.2.0)
- **Scope guard** (`integrations/scope_guard.py`): a deny-by-default gate every agent action passes before it runs. A denied action never executes; it fires AT-006 (audit, immediate halt of the agent, security alert).
- **Machine-readable permissions** for agt-001 to agt-003 in `agents/agent-registry.yaml`, translated from each agent's written scope, with its PROHIBITED red lines as explicit deny rules.
- Fail closed: unregistered agents, non-ACTIVE agents, malformed requests and agents with no permissions are denied and halted. An unreadable registry denies every action.
- A halted agent that keeps acting re-issues the halt once and escalates to Tier 2.
- Security alerts also go to the CSO (SMS + email) and to the SIEM under a `security` category.
- `permits()`: a side-effect-free check (no audit, no halt) so a gateway can narrow a request to what the agent may see before authorizing it.
- Enforcement point: the `ehr-mcp` gateway calls the scope guard on every tool call before any FHIR request (`AKSP_ENFORCEMENT=required`, `AKSP_AGENT_ID` set per deployment).

### Added — halt execution and audit store (policy v1.1.0)
- **Policy v1.1.0:** AT-003 fires on 2 consecutive failed FHIR sync cycles (conflict resolved). AT-005 is evaluated per reading and quarantines on the first impossible value ("sustained" removed). New `halt_execution` and `audit_store` sections.
- **Halt engine** (`integrations/halt.py`): pluggable adapter, HTTPS webhook by default, 3 attempts. Every halt is audited before and after. A failed or unconfigured halt is recorded as `KILL_SWITCH_HALT_FAILED` and escalates alerts to Tier 2. Replaces the logging-only halt stubs in the IoT validator and drift detector.
- **Tamper-evident audit log** (`integrations/audit_log.py`): append-only, SHA-256 hash-chained JSONL with sequence numbers, file locking and fsync; each record forwarded on logger `aksp.audit` for SIEM. `verify_chain()` detects edits, deletions and reordering.
- **AT-003 monitor** (`digital_twins/fhir_sync_monitor.py`): per-twin consecutive-failure counter, one halt per suspension, audited reinstatement.
- **Policy sync tests** fail CI if code constants drift from `protocol/killswitch-policy.yaml`.

### Changed
- `fhir_r4_client.validate_sync()` returns `cycle_failed` (one cycle's result) instead of `trigger_at003`; the monitor decides when AT-003 fires.

### Fixed — fail-closed safety
- **IoT validator (AT-005):** NaN, ±infinity, boolean and `None` values now fire AT-005 instead of passing as valid. Empty readings and readings with no recognized metrics fail closed. Unrecognized metrics are recorded on the result and logged (`UNRECOGNIZED_METRIC`) for rule review.
- **Drift detection (AT-004):** production values outside the baseline range now count toward PSI/KL via open-ended tail buckets (previously dropped; KL returned `NaN` on disjoint distributions). Empty or non-finite inputs now return `HALT` with `details.reason = "invalid_input"`.

### Fixed — FHIR authentication and alert logging
- **FHIR client:** replaced client-secret auth with SMART Backend Services. It signs a JWT client assertion (RS384, `exp` ≤ 5 min, unique `jti`, `iss`/`sub` = client ID, `aud` = token URL), requests `system/` scopes, and caches the token until 60 s before expiry. It rejects non-`https` token and FHIR URLs. Reads its config from the `.env.example` names (`FHIR_BASE_URL`, `SMART_*`), matching ehr-mcp.
- **FHIR client:** search audit events log parameter names only, never values, which can contain PHI. Tokens and assertions are never logged.
- **Alert dispatcher:** failed sends no longer log staff phone numbers, email addresses or raw exception text. They log the channel, recipient role and error type. Unconfigured channels (blank routing key or endpoint) are skipped instead of posted.
- `epic-webhook.yaml` and `.env.example` updated to match: private-key reference instead of a client secret, `system/` scopes, and the dispatcher variables the code actually reads.

### Added — sandbox integration tests
- `tests/sandbox/` (`make sandbox`, `pytest -m sandbox`; excluded from the default run). SMART Backend Services auth is tested end to end against the SMART Health IT reference server: tokens are issued for `system/*.read`, `system/*.rs` and resource scopes; the server rejects assertions with an unregistered key, an expired `exp` or the wrong `aud`; and tokens are cached. FHIR read/search, the IoT validator and `validate_sync` run on real Observation payloads from public HAPI R4.
- No secrets: each run generates and registers a throwaway RSA key. A `Sandbox integration` workflow runs on demand and weekly, separate from CI so a sandbox outage never blocks a merge.

### Fixed — docs
- CLAUDE.md trigger table now matches `protocol/killswitch-policy.yaml`: corrected the AT-001–AT-003 actions, added AT-006–AT-008, tiers, and implementation status per trigger. Flagged the open AT-003 threshold conflict (policy ">2 consecutive cycles" vs "2" in `fhir-sync-validation.yaml` and the README).

### Fixed — build and tooling
- Renamed Python modules to importable names (`digital_twins/`, `iot_validator.py`, `drift_detection.py`, `fhir_r4_client.py`, `alert_dispatcher.py`) and updated all references. The test suite previously collected zero tests.
- Repaired truncated `tests/test_iot_validator.py`; corrected the mislabeled `warning_distributions` fixture (it produced HALT, not WARNING).
- `pyproject.toml`: valid build backend (`setuptools.build_meta`), added missing `requests` dependency, `pythonpath` for pytest.
- CI now runs ruff, black and pytest on Python 3.11 and 3.12 (previously stubbed `echo` steps).
- Modules no longer call `logging.basicConfig()` on import; only the `__main__` examples configure logging.

### Added
- `.gitignore`; audit-before-halt ordering tests for both triggers; boundary tests for every plausibility rule.
- Repository standards shared with the other TFG repos: `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, PR template, issue forms (bug report, feature request, private security link), Dependabot, Codespaces devcontainer, CI and Codespaces README badges.
- `tools/scrub_check.py` client-term scrub check (with tests) and a CI job; the term list stays in a git-ignored `.scrub-terms` or the `SCRUB_TERMS` secret.

---

## [1.0.0] — 2026-04-06

### Added
- Initial protocol core: `killswitch-policy.yaml`, `escalation-tiers.md`, `override-procedures.md`, `reinstatement-checklist.md`
- Agent layer: manifest, watchdog, circuit breaker, state schema, confidence thresholds
- Digital twin layer: manifest, drift detection, FHIR sync validator, twin state schema, simulation guard
- Integration layer: Epic webhook listener, FHIR R4 client, IoT stream validator, alert dispatcher
- Governance layer: audit log schema, RBAC definitions, incident response template, data retention policy
- Documentation: architecture overview, threat taxonomy, compliance mapping, glossary
- Test suite: circuit breaker, drift detection, FHIR validator unit tests with mock fixtures
