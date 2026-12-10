"""
Sandbox: FHIR reads and kill-switch checks on real FHIR payloads from the
public HAPI R4 server.

HAPI's public data is community-submitted test data, so values are not
assumed plausible: tests check that each module makes the right decision for
whatever comes back, and never crashes on real-world payload shapes.
Resource content is never printed or logged.
"""

import math

import pytest

from integrations.fhir_r4_client import validate_sync
from integrations.iot_validator import PLAUSIBILITY_RULES, validate_reading

HEART_RATE_LOINC = "http://loinc.org|8867-4"


@pytest.fixture
def heart_rate_observations(hapi_client):
    resources = hapi_client.search_resources(
        "Observation",
        {"code": HEART_RATE_LOINC, "_count": "50"},
        requester_agent_id="agt-sandbox",
    )
    if not resources:
        pytest.skip("HAPI returned no heart-rate Observations")
    return resources


class TestFhirClientOnHapi:
    def test_search_returns_observations(self, heart_rate_observations):
        assert all(r["resourceType"] == "Observation" for r in heart_rate_observations)

    def test_read_round_trips_a_searched_resource(self, hapi_client, heart_rate_observations):
        target = heart_rate_observations[0]
        fetched = hapi_client.read_resource(
            "Observation", target["id"], requester_agent_id="agt-sandbox"
        )
        assert fetched["resourceType"] == "Observation"
        assert fetched["id"] == target["id"]


class TestKillSwitchOnRealPayloads:
    def test_iot_validator_decides_correctly_for_each_reading(self, heart_rate_observations):
        rule = PLAUSIBILITY_RULES["heart_rate_bpm"]
        checked = 0
        for n, obs in enumerate(heart_rate_observations):
            value = obs.get("valueQuantity", {}).get("value")
            if value is None:
                continue
            # Pseudonymized stream ID: never pass raw FHIR resource IDs to the validator.
            stream_id = f"sandbox-stream-{n:03d}"
            result = validate_reading(stream_id, "sandbox", {"heart_rate_bpm": value})
            expected_plausible = (
                isinstance(value, int | float)
                and not isinstance(value, bool)
                and math.isfinite(value)
                and rule["min"] <= value <= rule["max"]
            )
            assert result.valid is expected_plausible
            assert result.trigger_fired is (not expected_plausible)
            checked += 1
        if checked == 0:
            pytest.skip("No Observations with valueQuantity in this page")

    def test_validate_sync_flags_exactly_the_bad_resources(self, heart_rate_observations):
        result = validate_sync("Observation", heart_rate_observations)
        bad = [
            r
            for r in heart_rate_observations
            if "id" not in r or ("valueQuantity" not in r and "valueString" not in r)
        ]
        assert result["cycle_failed"] is bool(bad)
        assert result["valid"] is (not bad)
