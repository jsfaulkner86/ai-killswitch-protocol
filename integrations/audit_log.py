"""
AI Kill Switch Protocol — Tamper-Evident Audit Log
The Faulkner Group | Version 1.1.0
Compliance: FDA 21 CFR Part 11.10(a)(e), HIPAA 45 CFR 164.312(b)
Schema: governance/audit-log-schema.yaml

Append-only JSON Lines file in which every record carries the SHA-256 hash of
the record before it. Editing, deleting or reordering any record breaks the
chain, and verify_chain() reports the first broken record.

- Each append is flushed and fsync'd before returning ("flush immediately to
  immutable store", killswitch-policy.yaml data_handling_on_halt).
- Each record is also emitted on the "aksp.audit" logger as one JSON line, so
  the client's log shipper forwards it to the SIEM.
- Appends are serialized across threads (lock) and processes (file lock).
- In production, place the file on WORM storage (S3 Object Lock, Azure
  Immutable Blob or equivalent) per the audit schema. The hash chain makes
  tampering detectable; WORM storage makes it impossible.

No PHI: callers pass pseudonymized IDs only (CLAUDE.md PHI rules).
"""

import fcntl
import hashlib
import json
import logging
import os
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

logger = logging.getLogger("aksp.audit")

GENESIS_HASH = "0" * 64
DEFAULT_AUDIT_LOG_PATH = "./logs/aksp-audit.jsonl"


class AuditEvent(BaseModel):
    """Base event fields from governance/audit-log-schema.yaml."""

    audit_event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    event_type: str
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    agent_or_twin_id: str | None = None
    trigger_id: str | None = None
    tier: int | None = None
    system_component: str
    details: dict[str, Any] = Field(default_factory=dict)
    phi_present: bool = False


class ChainVerification(BaseModel):
    ok: bool
    records: int
    first_bad_seq: int | None = None
    reason: str | None = None


def _canonical(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), default=str).encode()


def _record_hash(record_without_hash: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(record_without_hash)).hexdigest()


def _read_last_line(f) -> str | None:
    """Return the last non-empty line of an open binary file, or None if empty."""
    f.seek(0, os.SEEK_END)
    pos = f.tell()
    if pos == 0:
        return None
    buf = b""
    while pos > 0:
        step = min(4096, pos)
        pos -= step
        f.seek(pos)
        buf = f.read(step) + buf
        lines = buf.rstrip(b"\n").split(b"\n")
        if len(lines) > 1 or pos == 0:
            return lines[-1].decode()
    return None


class AuditLog:
    """Hash-chained, append-only audit log backed by a JSON Lines file."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, event: AuditEvent) -> dict[str, Any]:
        """Append an event; returns the stored record (with seq, prev_hash, hash)."""
        body = event.model_dump(mode="json")
        with self._lock, open(self.path, "a+b") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                last = _read_last_line(f)
                if last:
                    prev = json.loads(last)
                    seq, prev_hash = prev["seq"] + 1, prev["hash"]
                else:
                    seq, prev_hash = 0, GENESIS_HASH
                record = {"seq": seq, "prev_hash": prev_hash, **body}
                record["hash"] = _record_hash(record)
                f.seek(0, os.SEEK_END)
                f.write(_canonical(record) + b"\n")
                f.flush()
                os.fsync(f.fileno())
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
        logger.info(json.dumps(record, sort_keys=True))
        return record


def verify_chain(path: str | Path) -> ChainVerification:
    """Recompute every hash; report the first record that was altered or removed."""
    path = Path(path)
    if not path.exists():
        return ChainVerification(ok=True, records=0)
    prev_hash, count = GENESIS_HASH, 0
    with open(path, encoding="utf-8") as f:
        for expected_seq, line in enumerate(f):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                return ChainVerification(
                    ok=False, records=count, first_bad_seq=expected_seq, reason="unparseable"
                )
            stored_hash = record.pop("hash", None)
            if record.get("seq") != expected_seq:
                return ChainVerification(
                    ok=False, records=count, first_bad_seq=expected_seq, reason="sequence gap"
                )
            if record.get("prev_hash") != prev_hash:
                return ChainVerification(
                    ok=False, records=count, first_bad_seq=expected_seq, reason="chain broken"
                )
            if _record_hash(record) != stored_hash:
                return ChainVerification(
                    ok=False, records=count, first_bad_seq=expected_seq, reason="hash mismatch"
                )
            prev_hash, count = stored_hash, count + 1
    return ChainVerification(ok=True, records=count)


# ---------------------------------------------------------------------------
# Process-wide default (configured from AUDIT_LOG_FILE_PATH; replaceable in tests)
# ---------------------------------------------------------------------------
_default: AuditLog | None = None


def get_audit_log() -> AuditLog:
    global _default
    if _default is None:
        _default = AuditLog(os.environ.get("AUDIT_LOG_FILE_PATH", DEFAULT_AUDIT_LOG_PATH))
    return _default


def set_audit_log(audit_log: AuditLog | None) -> None:
    global _default
    _default = audit_log


def audit(event: AuditEvent) -> dict[str, Any]:
    """Append to the process-wide audit log."""
    return get_audit_log().append(event)


if __name__ == "__main__":
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_AUDIT_LOG_PATH
    result = verify_chain(target)
    print(result.model_dump_json())
    sys.exit(0 if result.ok else 1)
