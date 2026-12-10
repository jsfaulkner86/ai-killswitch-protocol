"""
AI Kill Switch Protocol — Unit Tests: tamper-evident audit log
"""

import json
import logging
import threading

from integrations.audit_log import GENESIS_HASH, AuditEvent, AuditLog, verify_chain


def _event(n: int = 0, event_type: str = "DRIFT_CHECK") -> AuditEvent:
    return AuditEvent(
        event_type=event_type,
        agent_or_twin_id="twn-001",
        system_component="test",
        details={"n": n},
    )


def _lines(path):
    return path.read_text().splitlines()


class TestChain:
    def test_records_are_chained_from_genesis(self, tmp_path):
        log = AuditLog(tmp_path / "a.jsonl")
        r0, r1, r2 = (log.append(_event(i)) for i in range(3))
        assert (r0["seq"], r1["seq"], r2["seq"]) == (0, 1, 2)
        assert r0["prev_hash"] == GENESIS_HASH
        assert r1["prev_hash"] == r0["hash"]
        assert r2["prev_hash"] == r1["hash"]

    def test_intact_log_verifies(self, tmp_path):
        log = AuditLog(tmp_path / "a.jsonl")
        for i in range(5):
            log.append(_event(i))
        result = verify_chain(tmp_path / "a.jsonl")
        assert result.ok is True
        assert result.records == 5

    def test_chain_continues_across_instances(self, tmp_path):
        path = tmp_path / "a.jsonl"
        AuditLog(path).append(_event(0))
        r1 = AuditLog(path).append(_event(1))  # e.g. after a process restart
        assert r1["seq"] == 1
        assert verify_chain(path).ok

    def test_missing_file_verifies_as_empty(self, tmp_path):
        result = verify_chain(tmp_path / "none.jsonl")
        assert result.ok is True and result.records == 0


class TestTamperDetection:
    def _log_with(self, tmp_path, n=4):
        path = tmp_path / "a.jsonl"
        log = AuditLog(path)
        for i in range(n):
            log.append(_event(i))
        return path

    def test_edited_record_detected(self, tmp_path):
        path = self._log_with(tmp_path)
        lines = _lines(path)
        record = json.loads(lines[2])
        record["details"]["n"] = 999
        lines[2] = json.dumps(record)
        path.write_text("\n".join(lines) + "\n")
        result = verify_chain(path)
        assert result.ok is False
        assert result.first_bad_seq == 2
        assert result.reason == "hash mismatch"

    def test_deleted_record_detected(self, tmp_path):
        path = self._log_with(tmp_path)
        lines = _lines(path)
        del lines[1]
        path.write_text("\n".join(lines) + "\n")
        result = verify_chain(path)
        assert result.ok is False
        assert result.first_bad_seq == 1

    def test_reordered_records_detected(self, tmp_path):
        path = self._log_with(tmp_path)
        lines = _lines(path)
        lines[1], lines[2] = lines[2], lines[1]
        path.write_text("\n".join(lines) + "\n")
        assert verify_chain(path).ok is False

    def test_rehashed_forgery_still_breaks_the_chain(self, tmp_path):
        # An attacker who edits a record and recomputes its hash still breaks
        # the next record's prev_hash link.
        from integrations.audit_log import _record_hash

        path = self._log_with(tmp_path)
        lines = _lines(path)
        record = json.loads(lines[1])
        record["details"]["n"] = 42
        record.pop("hash")
        record["hash"] = _record_hash(record)
        lines[1] = json.dumps(record)
        path.write_text("\n".join(lines) + "\n")
        result = verify_chain(path)
        assert result.ok is False
        assert result.first_bad_seq == 2
        assert result.reason == "chain broken"


class TestOperational:
    def test_concurrent_appends_keep_a_valid_chain(self, tmp_path):
        log = AuditLog(tmp_path / "a.jsonl")
        threads = [
            threading.Thread(target=lambda i=i: [log.append(_event(i)) for _ in range(20)])
            for i in range(5)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        result = verify_chain(tmp_path / "a.jsonl")
        assert result.ok is True
        assert result.records == 100

    def test_each_record_forwarded_to_siem_logger(self, tmp_path, caplog):
        log = AuditLog(tmp_path / "a.jsonl")
        with caplog.at_level(logging.INFO, logger="aksp.audit"):
            record = log.append(_event(7, "KILL_SWITCH_TRIGGER"))
        forwarded = [json.loads(r.getMessage()) for r in caplog.records if r.name == "aksp.audit"]
        assert forwarded == [record]
