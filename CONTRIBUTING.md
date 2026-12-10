# Contributing

Bug reports, protocol questions and pull requests are welcome.

## Ground rules

- **Synthetic data only.** Test readings, distributions and FHIR resources must be invented. Never commit real patient data, credentials, client IDs or production endpoints. See [SECURITY.md](SECURITY.md).
- **Fail closed, never guess.** A kill switch that cannot evaluate its input must fire, not pass. Malformed, missing or non-finite input is a trigger condition, not something to skip.
- **Audit before halt.** The audit event is written before any halt or downstream action. Don't reorder `_audit_log()` and `_fire_halt_trigger()`.
- **Trigger IDs are a contract.** `AT-001` to `AT-008` are defined in [protocol/killswitch-policy.yaml](protocol/killswitch-policy.yaml). Change them there first, then in code and docs.
- **Every plausibility rule has a test.** A new rule in `integrations/iot_validator.py` needs a matching test in `tests/test_iot_validator.py`.

## Development

```bash
python3 -m venv .venv && source .venv/bin/activate
make install
make test      # pytest (offline)
make sandbox   # opt-in: real SMART auth + FHIR reads against public sandboxes
make lint      # ruff
make format    # black
```

Or click **Open in GitHub Codespaces** in the README for a ready-made environment.

## Pull requests

1. Write the failing test first, then the change. Include a test on the trigger-fired path.
2. Keep the protocol docs in `protocol/` in step with the code.
3. Add a line under **Unreleased** in [CHANGELOG.md](CHANGELOG.md).
