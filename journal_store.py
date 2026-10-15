"""Server-side Report Card journal: one copy shared by all your devices.

Records are upserted by id, so re-sending the same record never duplicates it.
Stored in DATA_DIR (Railway volume) as JSON per record.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from contextlib import closing
from typing import Any, Dict, List

MAX_RECORD_BYTES = 4000
MAX_LIST = 500


class Journal:
    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path or os.path.join(os.environ.get("DATA_DIR", "./data"), "nova_journal.db")

    def _conn(self) -> sqlite3.Connection:
        d = os.path.dirname(self.db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        c = sqlite3.connect(self.db_path, timeout=30)
        c.execute("PRAGMA journal_mode=WAL;")
        c.execute("PRAGMA busy_timeout=30000;")
        return c

    def init(self) -> None:
        with closing(self._conn()) as c:
            c.execute("""CREATE TABLE IF NOT EXISTS records (
                id TEXT PRIMARY KEY,
                resolved_at REAL NOT NULL,
                data TEXT NOT NULL)""")
            c.execute("CREATE INDEX IF NOT EXISTS ix_records_resolved ON records(resolved_at)")
            c.commit()

    def upsert(self, records: List[Dict[str, Any]]) -> int:
        rows = []
        for r in records:
            if not isinstance(r, dict):
                continue
            rid = r.get("id")
            if not isinstance(rid, str) or not rid or len(rid) > 120:
                continue
            ra = r.get("resolvedAt")
            if not isinstance(ra, (int, float)) or not math.isfinite(ra):
                ra = time.time() * 1000
            data = json.dumps(r, separators=(",", ":"), default=str)
            if len(data.encode("utf-8")) > MAX_RECORD_BYTES:
                continue
            rows.append((rid, float(ra), data))
        if not rows:
            return 0
        with closing(self._conn()) as c:
            c.executemany("INSERT OR REPLACE INTO records (id, resolved_at, data) VALUES (?,?,?)", rows)
            c.commit()
        return len(rows)

    def list_recent(self, limit: int = MAX_LIST) -> List[Dict[str, Any]]:
        with closing(self._conn()) as c:
            rows = c.execute("SELECT data FROM records ORDER BY resolved_at DESC LIMIT ?",
                             (min(max(limit, 1), MAX_LIST),)).fetchall()
        return [json.loads(r[0]) for r in rows]
