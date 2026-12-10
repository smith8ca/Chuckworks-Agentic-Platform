"""Append-only, hash-chained audit trail.

Each record carries the hash of the one before it, so any edit or deletion
breaks the chain and verify() reports where.
"""
import hashlib
import json
import threading
import time
from pathlib import Path

GENESIS = "0" * 64


class AuditLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last = self._tail_hash()

    def _tail_hash(self) -> str:
        if not self.path.exists():
            return GENESIS
        last = GENESIS
        for line in self.path.read_text().splitlines():
            if line.strip():
                last = json.loads(line)["hash"]
        return last

    def record(self, event: str, **data) -> dict:
        with self._lock:
            body = {"ts": round(time.time(), 3), "event": event, **data, "prev": self._last}
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
            rec = {**body, "hash": digest}
            with self.path.open("a") as f:
                f.write(json.dumps(rec, default=str) + "\n")
            self._last = digest
            return rec

    def read(self, limit: int | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        rows = [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]
        return rows[-limit:] if limit else rows

    def verify(self) -> tuple[bool, int | None]:
        """Return (ok, index of first bad record)."""
        prev = GENESIS
        for i, rec in enumerate(self.read()):
            body = {k: v for k, v in rec.items() if k != "hash"}
            if body.get("prev") != prev:
                return False, i
            if hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest() != rec["hash"]:
                return False, i
            prev = rec["hash"]
        return True, None

    def reset(self):
        with self._lock:
            if self.path.exists():
                self.path.unlink()
            self._last = GENESIS
