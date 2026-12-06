"""Trade idea helper: what the saved NIFTY history says about waiting for a pullback entry, plus a plain
market context. It reads only saved ticks, makes no outside calls and does not predict anything.

Pullback: for a CALL buyer a pullback means NIFTY falls `points`; for a PUT buyer it means NIFTY rises
`points`. Over saved minutes between 9:30 and 2:30 it counts how often that happened within 30 minutes
(so a limit order would have filled) and where price was 30 minutes after the fill, compared with any
random minute. Samples overlap, so the range treats each day as roughly one independent chance.
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Dict, List, Optional

import chartdata as CD

START_MIN, END_MIN, GRID_MIN, HORIZON_MIN = 9 * 60 + 30, 14 * 60 + 30, 10, 30


def _by_minute(ticks: List[Any]) -> Dict[int, float]:
    out: Dict[int, float] = {}
    for ts, p in ticks:
        dt = datetime.fromtimestamp(ts, CD.IST)
        out[dt.hour * 60 + dt.minute] = p
    return out


def _near(by: Dict[int, float], m: int) -> Optional[float]:
    for off in (0, -1, 1):
        v = by.get(m + off)
        if v is not None:
            return v
    return None


def pullback_stats(days: Dict[str, List[Any]], points: float, side: str) -> Dict[str, Any]:
    n = filled = rec_n = rec_k = base_n = base_k = 0
    used = set()
    rec_days = set()
    for d, ticks in days.items():
        by = _by_minute(ticks)
        if len(by) < 100:
            continue
        for m in range(START_MIN, END_MIN + 1, GRID_MIN):
            p0 = by.get(m)
            if p0 is None:
                continue
            n += 1
            used.add(d)
            later = _near(by, m + HORIZON_MIN)
            if later is not None:
                base_n += 1
                base_k += 1 if ((later > p0) if side == "CALL" else (later < p0)) else 0
            fill_m = fill_p = None
            for k in range(m + 1, m + HORIZON_MIN + 1):
                p = by.get(k)
                if p is not None and ((p <= p0 - points) if side == "CALL" else (p >= p0 + points)):
                    fill_m, fill_p = k, p
                    break
            if fill_m is None:
                continue
            filled += 1
            after = _near(by, fill_m + HORIZON_MIN)
            if after is None:
                continue
            rec_n += 1
            good = after > fill_p if side == "CALL" else after < fill_p
            rec_k += 1 if good else 0
            rec_days.add(d)
    out: Dict[str, Any] = {"points": round(points, 1), "samples": n, "days": len(used),
                           "fill_rate": round(filled / n, 3) if n else None,
                           "baseline_rate": round(base_k / base_n, 3) if base_n else None,
                           "recovered_rate": None, "low": None, "high": None, "recovered_days": len(rec_days)}
    if rec_n and rec_days:
        rate = rec_k / rec_n
        n_eff = len(rec_days)
        low, high = CD._wilson(int(round(rate * n_eff)), n_eff)
        out.update({"recovered_rate": round(rate, 3), "low": round(low, 3), "high": round(high, 3)})
    return out


def market_context(days: Dict[str, List[Any]], now: float) -> Optional[Dict[str, Any]]:
    names = sorted(days)
    if not names:
        return None
    session = names[-1]
    by = _by_minute(days[session])
    if not by:
        return None
    mins = sorted(by)
    last_m = mins[-1]
    price = by[last_m]

    def moved(back: int) -> Optional[float]:
        v = _near(by, last_m - back)
        return round(price - v, 1) if v is not None and last_m - back >= mins[0] else None

    st = CD.stretch_now(days)
    out: Dict[str, Any] = {
        "session": session, "is_today": session == CD._day(now), "price": round(price, 2),
        "day_high": round(max(by.values()), 2), "day_low": round(min(by.values()), 2),
        "moves": {"15": moved(15), "30": moved(30), "60": moved(60)},
        "atm": int(round(price / 50.0) * 50),
        "stretch": st if st.get("available") else None,
    }
    if st.get("available"):
        out["prev_close"] = st["prev_close"]
        out["change_pts"] = round(price - st["prev_close"], 1)
        out["change_pct"] = round((price / st["prev_close"] - 1) * 100, 2)
    return out


def build(store: Any, now: float, side: str, points: List[float]) -> Dict[str, Any]:
    days = CD._load_days(store, now)
    return {"context": market_context(days, now),
            "pullbacks": [pullback_stats(days, p, side) for p in points],
            "horizon_min": HORIZON_MIN, "server_time": now}
