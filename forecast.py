"""Range forecast: where NIFTY should be in 5, 10 and 30 minutes, scored against reality.

Method (transparent, no hidden model):
- Band centre = last price. No direction is predicted (random-walk assumption).
- Half-width = z * sigma_per_minute * sqrt(horizon) * price.
  sigma comes from the last 60 minutes of recorded prices.
- z = 1.2816 gives an 80% band IF the volatility estimate is right.

Scoring: a forecast is GOOD if the price at expiry is inside its band.
Judge calibration over many forecasts: coverage should be near 80%.
A wide band is easy to be inside, so average width is always shown beside coverage.
"""
from __future__ import annotations

import math
import os
import sqlite3
import time
from contextlib import closing
from typing import Any, Dict, List, Optional, Sequence, Tuple

Z_80 = 1.2816
HORIZONS = (5, 10, 30)
TARGET_COVERAGE = 0.80
DEFAULT_SIGMA = 0.0005          # 0.05% per minute if history is too short
MIN_RETURNS = 10


def sigma_per_minute(prices: Sequence[float]) -> float:
    rets = [math.log(b / a) for a, b in zip(prices, prices[1:]) if a > 0 and b > 0]
    if len(rets) < MIN_RETURNS:
        return DEFAULT_SIGMA
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    s = math.sqrt(var)
    return s if s > 0 else DEFAULT_SIGMA


def make_band(last: float, prices: Sequence[float], horizon: int, z: float = Z_80) -> Dict[str, float]:
    s = sigma_per_minute(prices)
    half = z * s * math.sqrt(horizon) * last
    return {
        "base": round(last, 2),
        "lo": round(last - half, 2),
        "hi": round(last + half, 2),
        "width": round(2 * half, 2),
        "sigma_pct": round(s * 100, 4),
    }


def direction_from_prices(prices: Sequence[float]) -> str:
    """Simple, fixed rule: CALL if the price is at or above where the window started, else PUT.
    It is a basic momentum rule. The logger measures how often it is right; it is not a proven edge."""
    if len(prices) < 2:
        return "CALL"
    return "CALL" if prices[-1] >= prices[0] else "PUT"


def nearest_price(ticks: Sequence[Tuple[float, float]], at: float, tolerance: float = 90.0) -> Optional[float]:
    best, best_d = None, None
    for ts, price in ticks:
        d = abs(ts - at)
        if d <= tolerance and (best_d is None or d < best_d):
            best, best_d = price, d
    return best


def summarize(scored: Sequence[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    out: Dict[int, Dict[str, Any]] = {}
    for h in HORIZONS:
        rows = [r for r in scored if r["horizon"] == h and r["status"] == "scored"]
        n = len(rows)
        if n == 0:
            out[h] = {"n": 0, "target": TARGET_COVERAGE}
            continue
        inside = sum(1 for r in rows if r["inside"])
        out[h] = {
            "n": n,
            "coverage": round(inside / n, 3),
            "target": TARGET_COVERAGE,
            "avg_width": round(sum(r["width"] for r in rows) / n, 2),
            "verdict": ("too few forecasts (need 100+)" if n < 100 else
                        "coverage close to target" if abs(inside / n - TARGET_COVERAGE) <= 0.05 else
                        "bands too narrow" if inside / n < TARGET_COVERAGE else
                        "bands too wide"),
        }
    return out


class ForecastStore:
    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or os.path.join(os.environ.get("DATA_DIR", "./data"), "nova_forecast.db")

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
            c.execute("CREATE TABLE IF NOT EXISTS ticks (ts REAL PRIMARY KEY, price REAL NOT NULL)")
            c.execute("""CREATE TABLE IF NOT EXISTS forecasts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                made_at REAL NOT NULL, expires_at REAL NOT NULL, horizon INTEGER NOT NULL,
                base REAL NOT NULL, lo REAL NOT NULL, hi REAL NOT NULL, width REAL NOT NULL,
                sigma_pct REAL, status TEXT NOT NULL DEFAULT 'open',
                actual REAL, inside INTEGER, resolved_at REAL)""")
            c.execute("CREATE INDEX IF NOT EXISTS ix_fc_status ON forecasts(status, expires_at)")
            try:
                c.execute("ALTER TABLE forecasts ADD COLUMN direction TEXT")
            except sqlite3.OperationalError:
                pass  # column already exists
            c.commit()

    def add_tick(self, ts: float, price: float) -> None:
        with closing(self._conn()) as c:
            c.execute("INSERT OR REPLACE INTO ticks (ts, price) VALUES (?,?)", (ts, price))
            c.commit()

    def ticks_between(self, t0: float, t1: float) -> List[Tuple[float, float]]:
        with closing(self._conn()) as c:
            return [(r[0], r[1]) for r in c.execute(
                "SELECT ts, price FROM ticks WHERE ts BETWEEN ? AND ? ORDER BY ts", (t0, t1)).fetchall()]

    def add_forecast(self, made_at: float, horizon: int, band: Dict[str, float], direction: str = "CALL") -> int:
        with closing(self._conn()) as c:
            cur = c.execute(
                "INSERT INTO forecasts (made_at, expires_at, horizon, base, lo, hi, width, sigma_pct, direction) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (made_at, made_at + horizon * 60, horizon, band["base"], band["lo"], band["hi"],
                 band["width"], band["sigma_pct"], direction))
            c.commit()
            return cur.lastrowid

    def resolve_due(self, now: float) -> int:
        """Score every open forecast whose time is up. Returns how many were scored or closed."""
        done = 0
        with closing(self._conn()) as c:
            rows = c.execute("SELECT id, expires_at, lo, hi FROM forecasts "
                             "WHERE status='open' AND expires_at <= ?", (now,)).fetchall()
            for fid, exp, lo, hi in rows:
                actual = nearest_price(self.ticks_between(exp - 120, exp + 120), exp, 90.0)
                if actual is None:
                    if now - exp > 900:   # no price within 15 minutes: market closed or feed down
                        c.execute("UPDATE forecasts SET status='no_data', resolved_at=? WHERE id=?", (now, fid))
                        done += 1
                    continue
                inside = 1 if lo <= actual <= hi else 0
                c.execute("UPDATE forecasts SET status='scored', actual=?, inside=?, resolved_at=? WHERE id=?",
                          (actual, inside, now, fid))
                done += 1
            c.commit()
        return done

    def open_forecasts(self) -> List[Dict[str, Any]]:
        with closing(self._conn()) as c:
            cur = c.execute("SELECT * FROM forecasts WHERE status='open' ORDER BY expires_at")
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def recent_scored(self, limit: int = 300) -> List[Dict[str, Any]]:
        with closing(self._conn()) as c:
            cur = c.execute("SELECT * FROM forecasts WHERE status IN ('scored','no_data') "
                            "ORDER BY expires_at DESC LIMIT ?", (min(max(limit, 1), 2000),))
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
