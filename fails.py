"""Fail report: sorts every losing NIFTY signal into one plain reason, so we can see what to fix.

Reads only saved signal rows (the same data as the Report Card). Information only: it changes no rule,
no alert and no result. The reasons are checked in order, and the first one that fits is used.
"""
from __future__ import annotations

from collections import OrderedDict
from typing import Any, Dict, List

REASONS = OrderedDict([
    ("expiry_day", "Expiry day: premium collapsed fast"),
    ("midday", "Midday lull: choppy, low-follow-through move"),
    ("weak_trend", "Weak trend: price was moving sideways, not in a straight line"),
    ("reversed_at_once", "Reversed at once: the breakout never got going"),
    ("gave_back", "Gave back profit: it moved our way, then came back"),
    ("reversed_later", "Held 15 minutes, then reversed by 30 minutes"),
    ("decay_spread", "Option lost value while NIFTY barely moved (decay and spread)"),
    ("against_us", "Price moved against us by 30 minutes"),
    ("other", "Other: no clear pattern"),
])
MIN_MOVE = 5.0        # NIFTY points: smaller than this counts as no follow-through
BIG_MOVE = 15.0       # NIFTY points against us, counts as a real reversal
GAVE_BACK = 10.0      # NIFTY points in our favour before it turned
DECAY_MOVE = 10.0     # NIFTY points: under this, a loss with little spot move is decay or spread


def reason(row: Dict[str, Any]) -> str:
    """One reason for one losing signal. Checked in order; the first match is used."""
    if row.get("is_expiry_day") == 1:
        return "expiry_day"
    if row.get("in_midday") == 1:
        return "midday"
    er = row.get("er_15")
    if er is not None and er < 0.35:
        return "weak_trend"
    mfe = row.get("mfe30", row.get("mfe30_pts"))
    mae = row.get("mae30", row.get("mae30_pts"))
    if mfe is not None and mae is not None:
        if mfe < MIN_MOVE and mae <= -BIG_MOVE:
            return "reversed_at_once"
        if mfe >= GAVE_BACK:
            return "gave_back"
    m15, m30, d = row.get("m15"), row.get("m30"), row.get("direction")
    if m15 is not None and m30 is not None and d:
        sign = 1 if d == "CALL" else -1
        if sign * m15 > 0 and sign * m30 < 0:
            return "reversed_later"
        if sign * m30 <= -BIG_MOVE:
            return "against_us"
        if abs(m30) < DECAY_MOVE:
            return "decay_spread"
    return "other"


def losers(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Signals that were traded (PASSED) and lost at the 30-minute horizon."""
    out = []
    for r in rows:
        if r.get("status") != "PASSED":
            continue
        pnl = r.get("net_pnl_30m")
        spot = r.get("m30")
        if pnl is not None:
            lost = pnl < 0
        elif spot is not None:
            lost = (spot < 0) if r.get("direction") == "CALL" else (spot > 0)
        else:
            continue
        if lost:
            out.append(r)
    return out


def report(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Count the losing signals by reason, with the total rupee loss for each reason."""
    bad = losers(rows)
    counts: Dict[str, Dict[str, Any]] = {k: {"label": v, "count": 0, "net_pnl": 0.0} for k, v in REASONS.items()}
    for r in bad:
        k = reason(r)
        counts[k]["count"] += 1
        counts[k]["net_pnl"] = round(counts[k]["net_pnl"] + float(r.get("net_pnl_30m") or 0.0), 2)
    total = len(bad)
    ranked = sorted(counts.items(), key=lambda kv: -kv[1]["count"])
    top = next(((k, v) for k, v in ranked if v["count"] > 0), None)
    summary = ("No losing trades in this rule version yet." if total == 0 else
               f"Most common reason: {top[1]['label']} ({top[1]['count']} of {total}). Fix this before anything else.")
    return {"total_losers": total, "reasons": [{"key": k, **v} for k, v in ranked], "summary": summary,
            "note": "Information only. Reasons are checked in order; the first one that fits is used."}


def outcomes(rows: List[Dict[str, Any]], limit: int = 12) -> List[Dict[str, Any]]:
    """Last traded NIFTY signals, with what price did 5, 15 and 30 minutes later, in the signal's direction."""
    out = []
    for r in rows:
        if r.get("status") != "PASSED":
            continue
        sign = 1 if r.get("direction") == "CALL" else -1
        steps = {}
        for h in (5, 15, 30):
            v = r.get(f"m{h}")
            steps[str(h)] = None if v is None else ("right" if sign * v > 0 else "wrong")
        out.append({"made_at": r.get("made_at"), "direction": r.get("direction"), "steps": steps})
    out.sort(key=lambda x: -(x["made_at"] or 0))
    return out[:limit]
