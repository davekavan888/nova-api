"""SENSEX data layer (phase 1): save one SENSEX price per minute, next to NIFTY, and read it back.

Separate table, separate code path. It never changes the NIFTY rules, the frozen rule version, or any signal.
Saves only during market hours and only on readings that changed, so frozen feeds do not fill the table.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))


class SensexStore:
    def __init__(self, store: Any) -> None:
        self.store = store

    def init(self) -> None:
        with closing(self.store._conn()) as c:
            c.execute("""CREATE TABLE IF NOT EXISTS sensex_ticks (
                ts REAL PRIMARY KEY, price REAL NOT NULL)""")
            c.execute("CREATE INDEX IF NOT EXISTS ix_sx_ts ON sensex_ticks(ts)")
            c.commit()

    def add(self, ts: float, price: Optional[float]) -> bool:
        """Save one reading. Returns True if saved. Ignores empty or non-positive prices."""
        try:
            p = float(price or 0)
        except (TypeError, ValueError):
            return False
        if p <= 0:
            return False
        with closing(self.store._conn()) as c:
            c.execute("INSERT OR REPLACE INTO sensex_ticks (ts, price) VALUES (?,?)", (ts, p))
            c.commit()
        return True

    def ticks_between(self, t0: float, t1: float) -> List[Tuple[float, float]]:
        with closing(self.store._conn()) as c:
            return [(r[0], r[1]) for r in c.execute(
                "SELECT ts, price FROM sensex_ticks WHERE ts BETWEEN ? AND ? ORDER BY ts", (t0, t1)).fetchall()]

    def day_summary(self, day: str) -> Dict[str, Any]:
        """Readings, first and last time and price for one IST day, for the health check."""
        start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=IST).timestamp()
        rows = self.ticks_between(start, start + 86400)
        if not rows:
            return {"day": day, "readings": 0}
        return {"day": day, "readings": len(rows),
                "first": datetime.fromtimestamp(rows[0][0], IST).strftime("%H:%M"),
                "last": datetime.fromtimestamp(rows[-1][0], IST).strftime("%H:%M"),
                "low": round(min(p for _, p in rows), 2), "high": round(max(p for _, p in rows), 2),
                "minutes_missing": max(0, 375 - len(rows))}
