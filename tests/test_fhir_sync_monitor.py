"""
AI Kill Switch Protocol — Unit Tests: FHIR sync monitor (AT-003)
"""

from digital_twins.fhir_sync_monitor import FhirSyncMonitor

GOOD = [{"resourceType": "Observation", "id": "o1", "valueQuantity": {"value": 72}}]
BAD = [{"resourceType": "Observation", "id": "o2"}]  # missing value


class TestConsecutiveFailures:
    def test_single_failed_cycle_does_not_fire(self, killswitch):
        m = FhirSyncMonitor()
        r = m.record_cycle("twn-001", "Observation", BAD)
        assert r.cycle_failed is True
        assert r.consecutive_failures == 1
        assert r.trigger_fired is False
        assert killswitch.adapter.requests == []

    def test_second_consecutive_failure_fires_at003(self, killswitch):
        m = FhirSyncMonitor()
        m.record_cycle("twn-001", "Observation", BAD)
        r = m.record_cycle("twn-001", "Observation", BAD)
        assert r.trigger_fired is True
        assert r.suspended is True
        halt = killswitch.adapter.requests[0]
        assert (halt.trigger_id, halt.action, halt.target_id) == (
            "AT-003",
            "suspend_twin_updates",
            "twn-001",
        )

    def test_success_resets_the_counter(self, killswitch):
        m = FhirSyncMonitor()
        m.record_cycle("twn-001", "Observation", BAD)
        m.record_cycle("twn-001", "Observation", GOOD)
        r = m.record_cycle("twn-001", "Observation", BAD)
        assert r.consecutive_failures == 1
        assert r.trigger_fired is False

    def test_twins_are_counted_separately(self, killswitch):
        m = FhirSyncMonitor()
        m.record_cycle("twn-001", "Observation", BAD)
        r = m.record_cycle("twn-002", "Observation", BAD)
        assert r.trigger_fired is False


class TestSuspension:
    def test_suspended_twin_does_not_refire(self, killswitch):
        m = FhirSyncMonitor()
        for _ in range(5):
            m.record_cycle("twn-001", "Observation", BAD)
        assert len(killswitch.adapter.requests) == 1
        assert m.is_suspended("twn-001")

    def test_good_cycle_does_not_lift_suspension(self, killswitch):
        m = FhirSyncMonitor()
        m.record_cycle("twn-001", "Observation", BAD)
        m.record_cycle("twn-001", "Observation", BAD)
        r = m.record_cycle("twn-001", "Observation", GOOD)
        assert r.suspended is True

    def test_reinstate_clears_suspension_and_is_audited(self, killswitch):
        m = FhirSyncMonitor()
        m.record_cycle("twn-001", "Observation", BAD)
        m.record_cycle("twn-001", "Observation", BAD)
        m.reinstate("twn-001", approved_by_role="cmio")
        assert not m.is_suspended("twn-001")
        assert "REINSTATEMENT_COMPLETED" in killswitch.audit_types()
        m.record_cycle("twn-001", "Observation", BAD)
        r = m.record_cycle("twn-001", "Observation", BAD)
        assert r.trigger_fired is True


class TestAuditTrail:
    def test_every_cycle_audited_and_trigger_precedes_halt(self, killswitch):
        m = FhirSyncMonitor()
        m.record_cycle("twn-001", "Observation", BAD)
        m.record_cycle("twn-001", "Observation", BAD)
        types = killswitch.audit_types()
        assert types.count("FHIR_SYNC_VALIDATION") == 2
        assert types.index("KILL_SWITCH_TRIGGER") < types.index("KILL_SWITCH_HALT")
        fired = [
            r
            for r in killswitch.audit_records()
            if r["event_type"] == "FHIR_SYNC_VALIDATION" and r["details"]["trigger_fired"]
        ]
        assert fired[0]["trigger_id"] == "AT-003"
