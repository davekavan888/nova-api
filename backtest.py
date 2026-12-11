"""Replay the opening-range signal and the regime gate on saved history, with an untouched holdout.

Spot-price moves only: this can show whether the regime gate removes weak signals, but it can never prove that
buying options made money (history has no real option spreads, decay or volatility changes).
Days are split in time order: oldest 60% to build rules, next 20% to check once, newest 20% sealed (holdout).
Opening the holdout is allowed once, is logged, and ends its use as an untouched test.
"""
from __future__ import annotations

import time
from contextlib import closing
from typing import Any, Dict, List, Optional, Tuple

import candles as CS
import rules as RU

SPLIT = (0.6, 0.2)
HORIZONS = (15, 30)
SIGNAL_START, SIGNAL_END, CONFIRM = 9 * 60 + 31, 15 * 60, 2     # same as the live signal log
MIN_DAYS = 20


def real_day(bars: List[Tuple[int, float, float, float, float]]) -> bool:
    d = RU.CONFIG["data"]
    if len(bars) < d["min_ticks_per_day"]:
        return False
    closes = [b[4] for b in bars]
    lo, hi = min(closes), max(closes)
    return lo > 0 and (hi - lo) / lo >= d["min_day_range_pct"]


def replay_day(bars: List[Tuple[int, float, float, float, float]]) -> List[Dict[str, Any]]:
    """Raw signals exactly as the live log makes them (2 readings beyond the range), tagged by the regime gate."""
    ib = [b for b in bars if 9 * 60 + 15 <= b[0] <= 9 * 60 + 30]
    if len(ib) < 10:
        return []
    ib_high, ib_low = max(b[2] for b in ib), min(b[3] for b in ib)
    pairs = [(b[0], b[4]) for b in bars]
    by_min = dict(pairs)
    state: Dict[str, Any] = {}
    out: List[Dict[str, Any]] = []
    last_passed: Optional[float] = None
    for idx, (m, price) in enumerate(pairs):
        if m < SIGNAL_START or m > SIGNAL_END:
            continue
        d = "CALL" if price > ib_high else "PUT" if price < ib_low else "WAIT"
        if d == state.get("dir"):
            state["pending"], state["count"] = None, 0
            continue
        if d != state.get("pending"):
            state["pending"], state["count"] = d, 1
        else:
            state["count"] = state.get("count", 0) + 1
        if state["count"] < CONFIRM:
            continue
        state["dir"] = d
        state["pending"], state["count"] = None, 0
        if d == "WAIT":
            continue
        reg = RU.classify(pairs[: idx + 1], ib_high, ib_low)
        status, why = RU.decide(d, reg["regime"], None, last_passed, m * 60.0)
        if status == "PASSED":
            last_passed = m * 60.0
        sign = 1 if d == "CALL" else -1
        moves = {}
        for h in HORIZONS:
            later = next((by_min[m + h + off] for off in (0, -1, 1) if (m + h + off) in by_min), None)
            moves[h] = round((later - price) * sign, 2) if later is not None else None
        out.append({"minute": m, "direction": d, "status": status, "reason": why, "regime": reg["regime"], "moves": moves})
    return out


def _stats(rows_by_day: Dict[str, List[float]]) -> Dict[str, Any]:
    vals = [v for vs in rows_by_day.values() for v in vs]
    n = len(vals)
    ci = RU.bootstrap_ci(rows_by_day)
    return {"n": n, "days": len([d for d, v in rows_by_day.items() if v]),
            "mean_pts": round(sum(vals) / n, 2) if n else None,
            "hit_rate": round(sum(1 for v in vals if v > 0) / n, 3) if n else None,
            "ci_low": ci[0] if ci else None, "ci_high": ci[1] if ci else None}


def _split_block(days: List[str], per_day: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"days": len(days), "from": days[0] if days else None, "to": days[-1] if days else None, "horizons": {}}
    for h in HORIZONS:
        groups: Dict[str, Dict[str, List[float]]] = {"all": {}, "passed": {}, "blocked": {}, "skipped": {}}
        for day in days:
            for s in per_day.get(day, []):
                mv = s["moves"][h]
                if mv is None:
                    continue
                for g in ("all", {"PASSED": "passed", "BLOCKED_SHADOW": "blocked", "COOLDOWN_SKIPPED": "skipped"}[s["status"]]):
                    groups[g].setdefault(day, []).append(mv)
        out["horizons"][str(h)] = {g: _stats(v) for g, v in groups.items()}
    return out


def build(store: CS.CandleStore, unlock_holdout: bool = False) -> Dict[str, Any]:
    days_all = store.days("NIFTY")
    names = sorted(d for d, bars in days_all.items() if real_day(bars))
    out: Dict[str, Any] = {"rule_version": RU.RULE_VERSION, "history_days": len(names),
                           "note": "Spot-price moves in NIFTY points, in the direction of the signal, before any option costs. "
                                   "A range that includes zero means no proof either way."}
    if len(names) < MIN_DAYS:
        out["status"] = "NOT_ENOUGH_HISTORY"
        out["message"] = f"Needs at least {MIN_DAYS} real trading days of candles; {len(names)} saved so far. Run the backfill first."
        return out
    n = len(names)
    a, b = int(n * SPLIT[0]), int(n * (SPLIT[0] + SPLIT[1]))
    parts = {"discovery": names[:a], "validation": names[a:b], "holdout": names[b:]}
    per_day = {d: replay_day(days_all[d]) for d in parts["discovery"] + parts["validation"] + (parts["holdout"] if unlock_holdout else [])}
    out["status"] = "OK"
    out["splits"] = {"discovery": _split_block(parts["discovery"], per_day), "validation": _split_block(parts["validation"], per_day)}
    if unlock_holdout:
        with closing(store.store._conn()) as c:
            c.execute("INSERT INTO holdout_unlocks (at, rule_version, note) VALUES (?,?,?)", (time.time(), RU.RULE_VERSION, "holdout opened"))
            c.commit()
        out["splits"]["holdout"] = _split_block(parts["holdout"], per_day)
        out["splits"]["holdout"]["sealed"] = False
    else:
        out["splits"]["holdout"] = {"days": len(parts["holdout"]), "from": parts["holdout"][0], "to": parts["holdout"][-1], "sealed": True}
    with closing(store.store._conn()) as c:
        out["holdout_unlocks"] = c.execute("SELECT COUNT(*) FROM holdout_unlocks").fetchone()[0]
    return out
