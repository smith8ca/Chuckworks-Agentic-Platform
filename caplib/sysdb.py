"""Mock system-of-record storage for the MCP tool servers (layer 8).

Each tool server owns one SQLite database seeded from data/seed.json, plus a
sandbox copy used by evals at deploy time, so eval runs never touch live data.
"""
import json
import sqlite3
import threading
from pathlib import Path

SEED = Path(__file__).resolve().parents[1] / "data" / "seed.json"


class SystemDB:
    def __init__(self, schema: str, loader):
        self.schema, self.loader = schema, loader
        self.lock = threading.Lock()
        self.reset()

    def _fresh(self):
        db = sqlite3.connect(":memory:", check_same_thread=False)
        db.row_factory = sqlite3.Row
        db.executescript(self.schema)
        self.loader(db, json.loads(SEED.read_text()))
        db.commit()
        return db

    def reset(self, sandbox_only=False):
        with self.lock:
            self.sandbox = self._fresh()
            if not sandbox_only:
                self.live = self._fresh()

    def q(self, sql, *args, sandbox=False):
        with self.lock:
            db = self.sandbox if sandbox else self.live
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def x(self, sql, *args, sandbox=False):
        with self.lock:
            db = self.sandbox if sandbox else self.live
            cur = db.execute(sql, args)
            db.commit()
            return cur
