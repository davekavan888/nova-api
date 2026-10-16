"""Automatic signal log: records CALL/PUT signals from the opening-range rule and scores them later.
Runs on the server, so no browser needs to be open. It never places orders.

Rule (same as the Trade Desk):
  CALL if price > ORB high, PUT if price < ORB low, otherwise WAIT.
A new signal is logged only after CONFIRM_TICKS consecutive minute readings agree,
so one noisy tick cannot create a signal.
"""
from __future__ import annotations

import math
from contextlib import closing
from typing import Any, Dict, List, Optional

from forecast import ForecastStore, nearest_price

HORIZONS = (5, 10, 15, 30)
CONFIRM_TICKS = 2
SIGNAL_START_MIN = 9 * 60 + 31   # ORB is complete at 9:31
SIGNAL_END_MIN = 15 * 60         # no new signals after 3:00 PM
PARTIAL_AFTER_SEC = 30 * 60 + 900


def _signed(direction: str, move: float) -> float:
    return move if direction == "CALL" else -move


class SignalLog:
    def __init__(self, store: ForecastStore) -> None:
        self.store = store

    def init(self) -> None:
        with closing(self.store._conn()) as c:
            c.execute("""CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                made_at REAL NOT NULL, direction TEXT NOT NULL, entry REAL NOT NULL,
                orb_high REAL, orb_low REAL, status TEXT NOT NULL DEFAULT 'open',
                m5 REAL, m10 REAL, m15 REAL, m30 REAL, mfe30 REAL, mae30 REAL)""")
            c.commit()

    def log(self, ts: float, direction: str, entry: float, orb_high: float, orb_low: float) -> int:
        with closing(self.store._conn()) as c:
            cur = c.execute("INSERT INTO signals (made_at, direction, entry, orb_high, orb_low) VALUES (?,?,?,?,?)",
                            (ts, direction, entry, orb_high, orb_low))
            c.commit()
            return cur.lastrowid

    def step(self, state: Dict[str, Any], ts: float, price: float,
             orb_high: float, orb_low: float, minutes_ist: int) -> Optional[int]:
        """Feed one minute reading. Returns the new signal id if one was logged."""
        if price > orb_high:
            d = "CALL"
        elif price < orb_low:
            d = "PUT"
        else:
            d = "WAIT"
        if d == state.get("sig_dir"):
            state["sig_pending"], state["sig_count"] = None, 0
            return None
        if d != state.get("sig_pending"):
            state["sig_pending"], state["sig_count"] = d, 1
        else:
            state["sig_count"] = state.get("sig_count", 0) + 1
        if state["sig_count"] >= CONFIRM_TICKS:
            state["sig_dir"] = d
            state["sig_pending"], state["sig_count"] = None, 0
            if d != "WAIT" and SIGNAL_START_MIN <= minutes_ist <= SIGNAL_END_MIN:
                return self.log(ts, d, price, orb_high, orb_low)
        return None

    def resolve_due(self, now: float) -> int:
        """Fill in the move at each horizon once its time has passed. Returns rows updated."""
        touched = 0
        with closing(self.store._conn()) as c:
            rows = c.execute("SELECT id, made_at, direction, entry, m5, m10, m15, m30, mfe30, mae30 "
                             "FROM signals WHERE status='open'").fetchall()
            for row in rows:
                sid, t0, d, entry = row[0], row[1], row[2], row[3]
                moves = dict(zip(HORIZONS, row[4:8]))
                mfe, mae = row[8], row[9]
                changed = False
                for h in HORIZONS:
                    if moves[h] is not None or t0 + h * 60 > now:
                        continue
                    target = t0 + h * 60
                    p = nearest_price(self.store.ticks_between(target - 90, target + 90), target, 90.0)
                    if p is not None:
                        moves[h] = round(p - entry, 2)
                        changed = True
                if moves[30] is not None and mfe is None:
                    path = [p for _, p in self.store.ticks_between(t0, t0 + 1800)]
                    if path:
                        signed = [_signed(d, p - entry) for p in path]
                        mfe, mae = round(max(signed), 2), round(min(signed), 2)
                        changed = True
                if changed:
                    done_all = all(moves[h] is not None for h in HORIZONS)
                    status = "done" if done_all else ("partial" if now - t0 > PARTIAL_AFTER_SEC else "open")
                    c.execute("UPDATE signals SET m5=?, m10=?, m15=?, m30=?, mfe30=?, mae30=?, status=? WHERE id=?",
                              (moves[5], moves[10], moves[15], moves[30], mfe, mae, status, sid))
                    touched += 1
            c.commit()
        return touched

    def _rows(self, limit: Optional[int] = None, only_finished: bool = True) -> List[Dict[str, Any]]:
        with closing(self.store._conn()) as c:
            where = "WHERE status IN ('done','partial')" if only_finished else ""
            q = f"SELECT * FROM signals {where} ORDER BY made_at DESC"
            cur = c.execute(q + (" LIMIT ?" if limit else ""), ((limit,) if limit else ()))
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def summary(self) -> Dict[int, Dict[str, Any]]:
        # Each horizon counts as soon as its move is known, even if longer horizons are still pending.
        rows = self._rows(only_finished=False)
        out: Dict[int, Dict[str, Any]] = {}
        for h in HORIZONS:
            signed = [_signed(r["direction"], r[f"m{h}"]) for r in rows if r[f"m{h}"] is not None]
            n = len(signed)
            if n == 0:
                out[h] = {"n": 0}
                continue
            wins = sum(1 for x in signed if x > 0)
            avg = sum(signed) / n
            if n < 100:
                verdict = "too few signals yet (need 100+)"
            elif wins / n > 0.5 and avg > 0:
                verdict = "positive so far, before costs"
            else:
                verdict = "not positive so far"
            out[h] = {"n": n, "hit_rate": round(wins / n, 3), "avg_signed_pts": round(avg, 2), "verdict": verdict}
        return out

    def recent(self, limit: int = 40) -> List[Dict[str, Any]]:
        return self._rows(limit, only_finished=False)
