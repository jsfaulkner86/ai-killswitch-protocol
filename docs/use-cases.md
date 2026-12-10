# AI Kill Switch Protocol — Use Cases

**The Faulkner Group | Version 1.0 | 2026-12-10**

This document shows what AKSP does in concrete clinical and operational situations: which signal fires, what the system does, who is notified, and what evidence is left behind. It is written for reviewers: CMIOs, CISOs, compliance officers, clinical informatics leads, and engineering teams evaluating AKSP for a health system or health tech product.

The scenarios are **illustrative**. The agents and twins named (`agt-001` Sepsis Sentinel, `agt-002` PriorAuth FastTrack, `agt-003` ClinDoc Assist, `agt-004` PPH Risk Scorer, `twn-001` to `twn-003`) are the reference entries in [`agents/agent-registry.yaml`](../agents/agent-registry.yaml) and [`digital_twins/twin-registry.yaml`](../digital_twins/twin-registry.yaml), not production deployments.

---

## How to read this document

Every use case carries a status, so a reader can tell running software from documented intent:

| Status | Meaning |
|---|---|
| ✅ **Implemented** | Runnable code in this repository with automated tests that exercise the trigger-fired path |
| 🟡 **Partial** | Some of the behaviour is implemented; the gap is stated |
| 📄 **Specified** | Defined in the protocol and governance documents; no runnable code yet |

All implemented halts follow the same sequence, defined in [`protocol/killswitch-policy.yaml`](../protocol/killswitch-policy.yaml) (`halt_execution`):

```
Signal → audit the decision → audit the trigger → send the halt → audit the outcome → alert people
```

The audit trail is written **before** the halt is sent. The one exception: if the audit store itself fails, the halt still goes out and the alert escalates to Tier 2. Stopping an unsafe system takes priority over the record.

---

## At a glance

| # | Use case | Who cares most | Trigger | Status |
|---|---|---|---|---|
| 1 | [Remote postpartum blood pressure monitoring: bad device data](#1-remote-postpartum-blood-pressure-monitoring-bad-device-data) | CMIO, nursing, remote monitoring program | AT-005 | ✅ |
| 2 | [Sepsis decision support tries to place an order](#2-sepsis-decision-support-tries-to-place-an-order) | CMIO, CISO | AT-006 | ✅ |
| 3 | [Prior authorization agent tries to deny a request on its own](#3-prior-authorization-agent-tries-to-deny-a-request-on-its-own) | Revenue cycle, compliance | AT-006 | ✅ |
| 4 | [Documentation assistant tries to sign a note](#4-documentation-assistant-tries-to-sign-a-note) | CMIO, HIM, compliance | AT-006 | ✅ |
| 5 | [Minimum necessary access to the patient chart](#5-minimum-necessary-access-to-the-patient-chart) | Privacy officer, CISO | AT-006 (via `ehr-mcp`) | ✅ |
| 6 | [An unknown or compromised agent reaches the EHR gateway](#6-an-unknown-or-compromised-agent-reaches-the-ehr-gateway) | CISO | AT-006 | ✅ |
| 6a | [An agent is about to score from incomplete data](#6a-an-agent-is-about-to-score-from-incomplete-data) | CMIO, patient safety | Input completeness (not a halt) | ✅ |
| 7 | [Risk model drift after deployment to a new site](#7-risk-model-drift-after-deployment-to-a-new-site) | Data science, CMIO, quality | AT-004 | ✅ |
| 8 | [Digital twin loses sync with the EHR](#8-digital-twin-loses-sync-with-the-ehr) | Clinical informatics, integration team | AT-003 | ✅ |
| 9 | [The halt itself fails](#9-the-halt-itself-fails) | CIO, CMIO | Any | ✅ |
| 10 | [Proving what happened: audit and investigation](#10-proving-what-happened-audit-and-investigation) | Compliance, legal, auditors | — | ✅ |
| 11 | [Bringing a halted agent back](#11-bringing-a-halted-agent-back) | CMIO, governance committee | — | 🟡 |
| 12 | [Clinician stops an agent at the bedside](#12-clinician-stops-an-agent-at-the-bedside) | Nursing, hospitalists | MT-001 | 📄 |
| 13 | [Ambient documentation invents a medication](#13-ambient-documentation-invents-a-medication) | CMIO, patient safety | AT-002 | 📄 |
| 14 | [Low-confidence recommendation](#14-low-confidence-recommendation) | CMIO | AT-001 | 📄 |
| 15 | [Agent stuck in a loop or slowing clinical workflow](#15-agent-stuck-in-a-loop-or-slowing-clinical-workflow) | Engineering, operations | AT-007, AT-008 | 📄 |
| 16 | [Ransomware or regulatory mandate: full shutdown](#16-ransomware-or-regulatory-mandate-full-shutdown) | CIO, CEO, CSO, legal | MT-003, MT-004 | 📄 |

---

## Agent safety: what an AI is allowed to do

AT-006 is a **deny-by-default** gate. Before any agent action runs, it is checked against that agent's allow list and deny list in the agent registry. A denied action never executes. The agent is halted, and the CSO and SIEM receive a security alert alongside the standard clinical notifications.

### 1. Remote postpartum blood pressure monitoring: bad device data

**Situation.** A health system runs a remote monitoring program for postpartum hypertension. Patients send home cuff readings, and an AI agent triages them for nurse follow-up. A cuff malfunctions and transmits a systolic reading of 340 mmHg.

**What AKSP does.**
- The IoT validator checks every reading against physiological plausibility limits before any agent sees it. Systolic above 300 mmHg cannot be a real measurement.
- AT-005 fires on the **first** impossible reading. There is no waiting period: one bad value is enough to stop it reaching a model.
- A quarantine request goes to the orchestration layer, which isolates the stream and stops the agents that depend on it.
- The on-call clinician is paged and the CMIO is notified.
- Unreadable values (blank, non-numeric, infinite) are treated the same way, and so is a reading made up only of metrics the validator does not recognize. The validator never vouches for data it cannot check. Unrecognized metrics that arrive alongside recognized ones are passed through but logged, so plausibility rules can be added for new devices.

**Why it matters.** A bad device value that reaches a triage model can create a false emergency or hide a real one. Quarantining the stream removes the bad input; the agent is not left reasoning from it.

**Important boundary.** AT-005 catches *impossible* values, not *dangerous* ones. A real reading of 165/110 is clinically alarming but physiologically possible, so it passes AT-005 and must be handled by the clinical alerting pathway. AKSP governs whether the AI can be trusted, not the patient's clinical status.

**Evidence.** [`integrations/iot_validator.py`](../integrations/iot_validator.py) · [`tests/test_iot_validator.py`](../tests/test_iot_validator.py)

### 2. Sepsis decision support tries to place an order

**Situation.** `agt-001` (Sepsis Sentinel) is approved to read vitals, labs and nursing notes, raise a sepsis advisory and page the on-call clinician. Its written scope says **"PROHIBITED: write orders, modify medications, alter care plans."** After a model update, it attempts to write a `MedicationRequest`.

**What AKSP does.**
- The scope guard finds `fhir.write:MedicationRequest` on the agent's explicit deny list. A deny rule always wins over an allow rule.
- The order is never written. The agent is halted at Tier 0.
- A security alert goes to the CSO and to the SIEM, tagged as a security event, in addition to the clinical notifications.
- If the halted agent keeps acting, the halt did not take effect. The first such attempt re-sends the halt and escalates to Tier 2 (CIO, legal, EHR liaison).

**Why it matters.** Decision support that crosses into ordering changes its risk profile, and potentially its regulatory classification. The boundary is enforced in software, not left to policy.

**Evidence.** [`integrations/scope_guard.py`](../integrations/scope_guard.py) · [`tests/test_scope_guard.py`](../tests/test_scope_guard.py) (red-line tests for each agent)

### 3. Prior authorization agent tries to deny a request on its own

**Situation.** `agt-002` (PriorAuth FastTrack) may read clinical notes, diagnoses, procedures and coverage, submit prior authorization requests, and update the work queue. Its scope says **"PROHIBITED: approve or deny clinical requests autonomously."**

**What AKSP does.** Any attempt at `payer.prior_auth:approve` or `payer.prior_auth:deny` is denied and the agent is halted with a security alert. Submitting a request remains allowed.

**Why it matters.** Automated decisions in utilization management are under intense regulatory and legal scrutiny. Keeping the approve and deny decisions with humans is a design decision, and AKSP makes it a technical control rather than a promise.

**Evidence.** Red-line tests in [`tests/test_scope_guard.py`](../tests/test_scope_guard.py)

### 4. Documentation assistant tries to sign a note

**Situation.** `agt-003` (ClinDoc Assist) drafts SOAP notes and suggests ICD-10 and CPT codes. Its scope says **"PROHIBITED: submit finalized notes without clinician attestation."**

**What AKSP does.** `ehr.note:finalize` and `ehr.note:sign` are on its deny list. Drafting is allowed; finalizing or signing halts the agent.

**Why it matters.** An unattested AI note in the legal medical record is a documentation integrity, billing and liability problem. The attestation step stays with the clinician.

**Evidence.** Red-line tests in [`tests/test_scope_guard.py`](../tests/test_scope_guard.py)

### 5. Minimum necessary access to the patient chart

**Situation.** An agent asks the EHR gateway ([`ehr-mcp`](https://github.com/jsfaulkner86/ehr-mcp)) for a patient's full clinical context: demographics, problems, medications and allergies. The sepsis agent is approved for demographics and vitals, but not for medications or allergies.

**What AKSP does.**
- The gateway asks AKSP which data types this agent may read. This check has no side effects: it is not audited and halts nothing.
- The context returned contains only the approved types. The rest are marked `withheld_by_scope`, so the agent knows its view is partial.
- The gateway's access token is itself limited to the approved types (per-agent SMART scopes), a second lock at the EHR that does not depend on the gateway check.
- Withholding data is **not** a violation and does not halt the agent. Only an agent with no access to the Patient record is refused outright.
- Every request is checked before the gateway sends anything to the EHR. The check sees data types only, never patient identifiers.

**Why it matters.** This puts HIPAA's minimum necessary standard (45 CFR 164.502(b)) into practice for AI agents, at the one point where all EHR access flows: the gateway.

**Evidence.** `ehr-mcp`: `ehr_mcp/killswitch.py`, `ehr_mcp/smart_scopes.py`, `tests/test_killswitch.py` (pending merge) · AKSP: `ScopeGuard.permits()` in [`integrations/scope_guard.py`](../integrations/scope_guard.py)

### 6. An unknown or compromised agent reaches the EHR gateway

**Situation.** A process that is not in the agent registry, or a registered agent whose status is no longer `ACTIVE`, sends requests to the EHR gateway. Or a request arrives in an unexpected shape, such as free text where a structured action should be.

**What AKSP does.**
- Unregistered agents, inactive agents and malformed requests are all denied and halted.
- An agent registered without an allow list can do nothing.
- Free text in a request is rejected and never written to logs, which blocks both PHI leakage and log injection.
- Agent identity comes from the deployment configuration, not from the agent. An agent cannot claim another agent's permissions.
- With enforcement switched on, the gateway refuses to start if it is misconfigured. If the agent registry cannot be read, every action is denied.

**Evidence.** [`tests/test_scope_guard.py`](../tests/test_scope_guard.py) · `ehr-mcp` `tests/test_killswitch.py`

### 6a. An agent is about to score from incomplete data

**Situation.** The sepsis agent needs current heart rate, respiratory rate, temperature and systolic blood pressure. The EHR returns no respiratory rate in the last four hours, and the lab search timed out. Without a rule, the agent scores anyway and the gap is invisible.

**What AKSP does.**
- Each agent declares its required inputs in the registry (`required_inputs`): a LOINC code and a maximum age for each vital or lab, or a whole section such as the problem list.
- The EHR gateway ([`ehr-mcp`](https://github.com/jsfaulkner86/ehr-mcp)) checks them on every call and names each missing input with a reason: not found, stale, not final, no value, retrieval failed, withheld by scope.
- If anything is missing the agent must abstain, and AKSP writes an `INPUT_INCOMPLETE` audit record with the input IDs only, never values.
- The agent is **not** halted: missing data is not agent misbehaviour.

**Example.** `agt-004` (PPH Risk Scorer) requires systolic BP and heart rate from the last hour and hemoglobin from the last 24 hours. It is registered as `PENDING_CLINICAL_SIGNOFF`, so it can do nothing at all until its obstetric clinical liaison approves its permissions and these time limits and sets it to `ACTIVE`.

**Watch for.** The maximum ages in the registry are placeholders until each agent's clinical liaison signs them off.

**Evidence.** `protocol/killswitch-policy.yaml` (`input_completeness`) · [`tests/test_scope_guard.py`](../tests/test_scope_guard.py) (`TestRequiredInputs`) · `ehr-mcp` `tests/test_contract.py` (pending merge)

---

## Model and digital twin safety: whether an AI can still be trusted

### 7. Risk model drift after deployment to a new site

**Situation.** An obstetric risk model, for example one predicting postpartum hemorrhage risk, was validated at one hospital and is deployed at a second hospital with a different patient mix and delivery practices. Over a few weeks, the inputs it sees no longer resemble its validation data.

**What AKSP does.**
- Drift detection compares the live input distribution against the validation baseline using PSI and KL divergence.
- PSI ≥ 0.10 or KL ≥ 0.05 raises a warning for closer monitoring.
- PSI ≥ 0.20 or KL ≥ 0.10 fires AT-004 and suspends the model's inference. Its outputs stop reaching clinicians.
- Values outside the baseline range are counted, not discarded. Empty or corrupt input suspends the model rather than passing silently.

**Why it matters.** A model can stay technically "up" while quietly becoming wrong for the population in front of it. Drift detection turns that silent degradation into an explicit, audited stop. Monitoring like this also supports the post-deployment performance expectations regulators increasingly attach to AI-enabled clinical software.

**Evidence.** [`digital_twins/drift_detection.py`](../digital_twins/drift_detection.py) · [`tests/test_drift_detection.py`](../tests/test_drift_detection.py)

### 8. Digital twin loses sync with the EHR

**Situation.** `twn-001` (an ICU patient twin) refreshes from the EHR over FHIR R4. An interface change starts returning Observations without values.

**What AKSP does.**
- Each sync cycle is validated.
- One failed cycle is recorded but tolerated, to absorb transient errors.
- Two consecutive failures fire AT-003. The twin stops accepting updates, so it is not simulating from a corrupted copy of the patient. One successful cycle resets the count.
- A suspended twin stays suspended until it is reinstated, and the reinstatement is audited.

**Evidence.** [`digital_twins/fhir_sync_monitor.py`](../digital_twins/fhir_sync_monitor.py) · [`tests/test_fhir_sync_monitor.py`](../tests/test_fhir_sync_monitor.py)

---

## Operational resilience: when the safety system itself is under stress

### 9. The halt itself fails

**Situation.** A trigger fires, but the orchestration layer that actually stops agents is down or misconfigured.

**What AKSP does.**
- The halt is retried. If it still fails, the failure is recorded as `KILL_SWITCH_HALT_FAILED` and the alert escalates to Tier 2: the CIO, legal and the EHR liaison are notified that a human must stop the system.
- If no orchestration endpoint is configured at all, every halt is treated as failed. A kill switch with nowhere to send the halt must not fail silently.
- If the audit store is down, the halt still goes out and the alert escalates with "AUDIT WRITE FAILED".

**Evidence.** [`integrations/halt.py`](../integrations/halt.py) · [`tests/test_halt.py`](../tests/test_halt.py)

---

## Governance and evidence

### 10. Proving what happened: audit and investigation

**Situation.** Six months after an AI-related safety event, the compliance team, a regulator or opposing counsel asks what happened, in what order, and whether the record has been altered.

**What AKSP does.**
- Every decision, trigger, halt outcome and alert is written to an append-only audit log.
- Each record carries a sequence number and the SHA-256 hash of the record before it, so any edit, deletion or reordering breaks the chain at a specific point.
- One command verifies a log file and reports the first broken record.
- Every record is also sent to the SIEM, giving a second copy outside the application's control.
- Records carry pseudonymized identifiers only, never patient names, MRNs or dates of birth.

**Why it matters.** This supports HIPAA audit controls and integrity requirements (45 CFR 164.312(b) and (c)(1)); see [`docs/compliance-mapping.md`](compliance-mapping.md). A hash chain proves the log has not been altered. On its own it is not write-once (WORM) storage: production deployments should also ship records to immutable storage, which is on the roadmap (`audit_store` in the policy).

**Evidence.** [`integrations/audit_log.py`](../integrations/audit_log.py) · [`tests/test_audit_log.py`](../tests/test_audit_log.py)

### 11. Bringing a halted agent back

**Situation.** A halted agent or twin has been investigated and fixed, and the team wants it back in service.

**What AKSP does.**
- The [reinstatement checklist](../protocol/reinstatement-checklist.md) defines five phases: technical validation, clinical validation, governance sign-off, phased reinstatement and post-reinstatement review.
- In code, AT-003 and AT-006 suspensions can only be lifted by an explicit, audited reinstatement that records the approving role.

**Gap.** The checklist phases, approvals and dual sign-off are documented, not enforced in software.

**Evidence.** [`protocol/reinstatement-checklist.md`](../protocol/reinstatement-checklist.md) · `reinstate()` tests in [`tests/test_scope_guard.py`](../tests/test_scope_guard.py) and [`tests/test_fhir_sync_monitor.py`](../tests/test_fhir_sync_monitor.py)

---

## Specified, not yet built

These use cases are defined in the protocol and governance documents. Each is shown with its trigger so reviewers can see the intended design. None has runnable code yet.

### 12. Clinician stops an agent at the bedside

A charge nurse or hospitalist disagrees with an agent's recommendation and halts it from the clinical interface (MT-001, Tier 1, within 5 seconds). Authority is defined in [`governance/roles-and-permissions.yaml`](../governance/roles-and-permissions.yaml). There is no clinician-facing halt interface or EHR integration yet.

### 13. Ambient documentation invents a medication

An ambient documentation tool drafts a note listing a medication the patient is not on and that was never discussed. AT-002 (hallucination or clinical implausibility) is meant to catch output that is clinically implausible or contradicts the record, and halt the agent. The policy names the approach (semantic contradiction checks plus clinical ontology validation); it is not built.

### 14. Low-confidence recommendation

A decision support agent produces a recommendation below its approved confidence threshold. AT-001 halts the agent instead of letting a weak recommendation reach a clinician. Thresholds per agent are defined in [`agents/confidence-threshold.yaml`](../agents/confidence-threshold.yaml); the check is not built.

### 15. Agent stuck in a loop or slowing clinical workflow

An agent exceeds 50 iterations on one task (AT-008, immediate halt), or responds slower than 5 seconds three times in a row (AT-007, graceful halt). Both are defined in [`agents/watchdog.yaml`](../agents/watchdog.yaml).

### 16. Ransomware or regulatory mandate: full shutdown

During a cyberattack, or on an FDA, OIG or CMS directive, executives shut down the entire AI platform (MT-003 or MT-004, Tier 3, within 15 minutes, dual authorization). Defined in [`protocol/escalation-tiers.md`](../protocol/escalation-tiers.md) and [`protocol/override-procedures.md`](../protocol/override-procedures.md).

---

## What AKSP is not

- **Not a clinical alerting system.** It decides whether an AI system can be trusted to keep running, not whether a patient needs care. Clinical deterioration alerts stay with clinical systems and clinical staff.
- **Not a regulatory clearance.** AKSP supports governance, audit and quality-system expectations. It does not by itself make a product compliant, cleared or certified.
- **Not a replacement for the EHR's own audit trail.** EHR access logs remain the system of record for who viewed what. AKSP records the AI governance decisions around that access.
- **Only as strong as its enforcement points.** The scope guard protects actions that are routed through it. Agents that reach clinical systems directly, bypassing the gateway, are outside its control. Network and identity controls must close those paths.

---

## Related documents

- [Architecture overview](architecture-overview.md)
- [Threat taxonomy](threat-taxonomy.md): maps threats to triggers
- [Compliance mapping](compliance-mapping.md)
- [Escalation tiers](../protocol/escalation-tiers.md)
- [Kill switch policy](../protocol/killswitch-policy.yaml): the source of truth for every trigger
