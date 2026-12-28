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


# ---- phase 2: SENSEX regime, checklist and alerts (same frozen rules as NIFTY, no option quote yet) -------------

import rules as RU  # noqa: E402
import desk as DK  # noqa: E402
from alerts import AlertBot, START_MIN, END_MIN  # noqa: E402
from typing import Callable  # noqa: E402


def sensex_pairs(store: "SensexStore", now: float, day: str) -> List[Tuple[int, float]]:
    """(minute of day, last price in that minute) for one IST day, in time order."""
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=IST).timestamp()
    by: Dict[int, float] = {}
    for t, x in store.ticks_between(start, min(now, start + 86400)):
        dt = datetime.fromtimestamp(t, IST)
        by[dt.hour * 60 + dt.minute] = x
    return sorted(by.items())


def sensex_regime(pairs: List[Tuple[int, float]], high: Optional[float], low: Optional[float]) -> Dict[str, Any]:
    """The same efficiency-ratio and acceptance regime rules as NIFTY (rules.classify)."""
    return RU.classify(pairs, high, low)


class SensexAlertBot(AlertBot):
    """Alerts for SENSEX new setups. Same bot and chat as NIFTY, labelled SENSEX so the two never mix."""

    def __init__(self) -> None:
        super().__init__()
        self.last_dir: Optional[str] = None
        self.inside_since_last = True
        self.sent_sx = 0
        self.last_sx_ts = 0.0

    def check_new(self, ts: float, price: float, high: float, low: float, minutes: int,
                  gate: Optional[Callable[[str], Any]] = None) -> Optional[str]:
        if not self.configured():
            return None
        if not (START_MIN <= minutes <= END_MIN):
            self.dir, self.count, self.inside_since_last = "WAIT", 0, True
            return None
        raw = DK.direction_for(price, high, low)[0] or "WAIT"
        if raw == "WAIT":
            self.inside_since_last = True
            self.dir, self.count = "WAIT", 0
            return None
        self.count = self.count + 1 if raw == self.dir else 1
        self.dir = raw
        if self.count != 2:          # confirm on two readings, as NIFTY does
            return None
        if not (self.last_dir is None or raw != self.last_dir or self.inside_since_last):
            return None
        if gate is not None:
            allowed, _why = gate(raw)
            if not allowed:
                return None
        level = high if raw == "CALL" else low
        when = datetime.fromtimestamp(ts, IST).strftime("%I:%M %p").lstrip("0")
        text = (f"SENSEX · NEW SETUP · {raw} · {when}\n"
                f"SENSEX now {price:.0f}. {abs(price - level):.0f} pts {'above the opening-range high' if raw == 'CALL' else 'below the opening-range low'} "
                f"({level:.0f}).\n"
                "Option strike and premium for SENSEX are not connected yet.\n\n"
                "Paper signal, not an order. Not investment advice.")
        if self.send(text):
            self.last_dir, self.inside_since_last = raw, False
            self.sent_sx += 1
            self.last_sx_ts = ts
            return raw
        return None
