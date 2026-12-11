"""Frozen rules for the paper test, plus pure helpers (regime gate, tags, charges, bootstrap).

Everything that can change a result lives in CONFIG. RULE_VERSION is a short hash of CONFIG and is saved on
every prediction and signal row, so changing any number starts a new version and old rows are never mixed in.
Only two things hard-block a signal: the regime gate and the spread gate. All other readings are tags that
are saved and judged later. Nothing here predicts anything or places orders.
"""
from __future__ import annotations

import hashlib
import json
import random
import statistics
from typing import Any, Dict, List, Optional, Sequence, Tuple

CONFIG: Dict[str, Any] = {
    # Buffer is 0 on purpose: the raw signal itself is "2 closes beyond the opening range", so acceptance is met at the
    # moment the signal is logged. A 5-point buffer made the gate ask for more than the signal had yet done, so almost
    # nothing could pass when the row was tagged. The efficiency ratio is the only regime filter.
    "regime": {"er_bars": 15, "er_trend": 0.35, "er_chop": 0.30, "accept_closes": 2,
               "buffer_min_pts": 0.0, "buffer_ib_fraction": 0.0, "max_span_min": 20},
    "gates": {"hard_block": ["regime", "spread"], "spread_max_pct": 0.015, "cooldown_min": 30},
    "tags": {"ib_wide_ratio": 1.75, "ib_history_days": 10, "ib_min_days": 5, "nr4_ratio": 0.65, "gap_pct": 0.0075,
             "midday": ["11:30", "13:15"],
             "buckets": [["OPEN_0930_1045", "09:30", "10:45"], ["MID_1045_1315", "10:45", "13:15"],
                         ["LATE_1315_1500", "13:15", "15:00"]]},
    "data": {"skip_stale_ticks": True, "min_ticks_per_day": 200, "min_day_range_pct": 0.0015},
    "quotes": {"snapshot_minutes": [5, 10, 15, 30], "expire_after_sec": 600, "max_per_minute": 3, "max_tries": 3},
    # Verify every rate on Angel One's calculator and your first contract note (STT 0.15% on sell premium is confirmed).
    "charges": {"brokerage_per_order": 20.0, "stt_sell": 0.0015, "exchange_txn": 0.000355299,
                "sebi": 0.000001, "stamp_buy": 0.00003, "gst": 0.18},
    "stats": {"min_independent": 100, "bootstrap_resamples": 5000, "confidence": 0.95, "seed": 7},
}
RULE_VERSION = hashlib.sha256(json.dumps(CONFIG, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:10]


def _m(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def time_bucket(minutes: int) -> str:
    for name, a, b in CONFIG["tags"]["buckets"]:
        if _m(a) <= minutes < _m(b):
            return name
    return "OUTSIDE"


def in_midday(minutes: int) -> bool:
    a, b = CONFIG["tags"]["midday"]
    return _m(a) <= minutes < _m(b)


# ---- Dalton-style regime gate: balance (chop) versus imbalance (trend) -------------------------------

def classify(pairs: Sequence[Tuple[int, float]], ib_high: Optional[float], ib_low: Optional[float]) -> Dict[str, Any]:
    """pairs = (minute of day, close) in time order. Uses the last er_bars+1 closes and the opening range."""
    c = CONFIG["regime"]
    out: Dict[str, Any] = {"regime": "NO_DATA", "er_15": None, "buffer": None,
                           "ib_width": round(ib_high - ib_low, 2) if ib_high and ib_low else None}
    n = c["er_bars"] + 1
    if not ib_high or not ib_low or ib_high <= ib_low or len(pairs) < n:
        return out
    last = list(pairs)[-n:]
    if last[-1][0] - last[0][0] > c["max_span_min"]:       # gaps in the data: do not judge
        return out
    closes = [p for _, p in last]
    path = sum(abs(b - a) for a, b in zip(closes, closes[1:]))
    er = abs(closes[-1] - closes[0]) / path if path > 0 else 0.0
    buf = max(c["buffer_min_pts"], c["buffer_ib_fraction"] * (ib_high - ib_low))
    tail = closes[-c["accept_closes"]:]
    up = all(x > ib_high + buf for x in tail)
    down = all(x < ib_low - buf for x in tail)
    outside = closes[-1] > ib_high or closes[-1] < ib_low
    if up and er >= c["er_trend"]:
        regime = "IMBALANCED_UP"
    elif down and er >= c["er_trend"]:
        regime = "IMBALANCED_DOWN"
    elif outside and (up or down) and c["er_chop"] <= er < c["er_trend"]:
        regime = "TRANSITION"
    else:
        regime = "BALANCED_CHOP"
    out.update({"regime": regime, "er_15": round(er, 3), "buffer": round(buf, 2)})
    return out


def invalidated(direction: str, closes: Sequence[float], ib_high: float, ib_low: float) -> bool:
    """CALL is wrong if 2 closes in a row are back below the opening-range high; PUT mirrors it."""
    k = CONFIG["regime"]["accept_closes"]
    if len(closes) < k:
        return False
    tail = list(closes)[-k:]
    return all(x < ib_high for x in tail) if direction == "CALL" else all(x > ib_low for x in tail)


def decide(direction: str, regime: str, spread: Optional[float], last_passed_ts: Optional[float],
           ts: float) -> Tuple[str, Optional[str]]:
    """Regime gate first, then spread gate, then de-clustering. Everything else is only a tag."""
    want = "IMBALANCED_UP" if direction == "CALL" else "IMBALANCED_DOWN"
    if regime != want:
        return "BLOCKED_SHADOW", regime if regime in ("BALANCED_CHOP", "TRANSITION", "NO_DATA") else "REGIME_OPPOSITE"
    if spread is not None and spread > CONFIG["gates"]["spread_max_pct"]:
        return "BLOCKED_SHADOW", "SPREAD_GATE"
    if last_passed_ts is not None and ts - last_passed_ts < CONFIG["gates"]["cooldown_min"] * 60:
        return "COOLDOWN_SKIPPED", "COOLDOWN"
    return "PASSED", None


# ---- Crabel-style and other tags (saved, never blocking) ---------------------------------------------

def _range(vals: List[float]) -> Optional[float]:
    return max(vals) - min(vals) if len(vals) >= 2 else None


def nr4_tag(by_min: Dict[int, float], now_min: int) -> Optional[int]:
    """1 if the latest finished 5-minute bar was the narrowest of the last 4, or the last 15 minutes were
    unusually quiet (at most nr4_ratio of today's median 15-minute range). None if it cannot be judged."""
    cur = now_min // 5
    bars = [_range([by_min[m] for m in range(b * 5, b * 5 + 5) if m in by_min]) for b in range(cur - 4, cur)]
    first = None
    if None not in bars:
        first = bars[-1] <= min(bars[:-1])

    def win(end: int) -> Optional[float]:
        return _range([by_min[m] for m in range(end - 14, end + 1) if m in by_min])

    second = None
    if by_min:
        ends = list(range(min(by_min) + 14, now_min, 5))
        rs = [r for r in (win(e) for e in ends) if r is not None]
        prev = win(now_min - 1)
        if len(rs) >= 3 and prev is not None:
            second = prev <= CONFIG["tags"]["nr4_ratio"] * statistics.median(rs)
    if first is None and second is None:
        return None
    return 1 if (first or second) else 0


def ib_width_from_ticks(day_ticks: Sequence[Tuple[float, float]]) -> Optional[float]:
    """Opening-range width (09:15 to 09:30) from saved prices; needs at least 10 readings."""
    from datetime import datetime, timedelta, timezone
    ist = timezone(timedelta(hours=5, minutes=30))
    vals = []
    for ts, p in day_ticks:
        dt = datetime.fromtimestamp(ts, ist)
        if 9 * 60 + 15 <= dt.hour * 60 + dt.minute <= 9 * 60 + 30:
            vals.append(p)
    return round(max(vals) - min(vals), 2) if len(vals) >= 10 else None


def ib_ratio(today_width: Optional[float], past_widths: Sequence[float]) -> Optional[float]:
    t = CONFIG["tags"]
    past = list(past_widths)[-t["ib_history_days"]:]
    if not today_width or len(past) < t["ib_min_days"]:
        return None
    med = statistics.median(past)
    return round(today_width / med, 2) if med > 0 else None


def gap_tag(open_today: Optional[float], prev_close: Optional[float]) -> Optional[int]:
    if not open_today or not prev_close:
        return None
    return 1 if abs(open_today / prev_close - 1) >= CONFIG["tags"]["gap_pct"] else 0


# ---- Option money: spread, charges, net result -------------------------------------------------------

def spread_pct(bid: Any, ask: Any, ltp: Any) -> Optional[float]:
    try:
        b, a, l = float(bid), float(ask), float(ltp)
    except (TypeError, ValueError):
        return None
    if b <= 0 or a <= 0 or l <= 0 or a < b:
        return None
    return round((a - b) / l, 5)


def charges(buy_value: float, sell_value: float) -> Dict[str, float]:
    c = CONFIG["charges"]
    turnover = buy_value + sell_value
    brokerage = c["brokerage_per_order"] * 2
    exch = c["exchange_txn"] * turnover
    sebi = c["sebi"] * turnover
    gst = c["gst"] * (brokerage + exch + sebi)
    parts = {"brokerage": brokerage, "stt": c["stt_sell"] * sell_value, "exchange": exch, "sebi": sebi,
             "stamp": c["stamp_buy"] * buy_value, "gst": gst}
    parts["total"] = sum(parts.values())
    return {k: round(v, 2) for k, v in parts.items()}


def net_pnl(entry_ask: float, exit_bid: float, lot: int) -> float:
    """Buy at the ask, sell at the bid, minus every charge. Rupees for one lot."""
    return round((exit_bid - entry_ask) * lot - charges(entry_ask * lot, exit_bid * lot)["total"], 2)


def bootstrap_ci(by_day: Dict[str, List[float]]) -> Optional[Tuple[float, float]]:
    """95% interval for the average result per trade, resampling whole trading days (fixed seed, repeatable)."""
    days = [v for v in by_day.values() if v]
    if len(days) < 2:
        return None
    s = CONFIG["stats"]
    rng = random.Random(s["seed"])
    means = []
    for _ in range(s["bootstrap_resamples"]):
        tot = cnt = 0
        for _ in range(len(days)):
            d = days[rng.randrange(len(days))]
            tot += sum(d)
            cnt += len(d)
        means.append(tot / cnt)
    means.sort()
    a = (1 - s["confidence"]) / 2
    return round(means[int(a * len(means))], 2), round(means[min(len(means) - 1, int((1 - a) * len(means)))], 2)
