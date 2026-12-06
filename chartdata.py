"""Chart data and the "stretch" reading for the dashboard.

Reads only what the server already saved (ticks and forecasts). It makes no outside calls, places
no orders and predicts nothing new: the chart redraws the forecasts the recorder already made,
coloured by how they scored.

Stretch = how far the price is from the previous close, in "daily sigmas". One sigma is the usual
daily move: the standard deviation of recent close-to-close returns. It is information only.
The backtest counts, once per day, what happened 30 minutes after price first reached each
stretch level, so the idea is measured before anyone relies on it.
"""
from __future__ import annotations

import math
import statistics

import rules as RU
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))
LOOKBACK_DAYS = 40
MIN_DAYS_FOR_SIGMA = 8
MINUTES_PER_SESSION = 375
FALLBACK_MINUTE_SIGMA = 0.0005
GRID_START, GRID_END, GRID_STEP = 9 * 60 + 30, 15 * 60, 5   # minutes after midnight, IST
OUTCOME_MIN = 30
BUCKETS = ((1.0, 1.5, "1.0 to 1.5"), (1.5, 2.0, "1.5 to 2.0"), (2.0, 99.0, "2.0 or more"))
MIN_DAYS_VERDICT = 20
CACHE_SECONDS = 15
_cache: Dict[str, Tuple[float, Any]] = {}


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d")


def _real_day(ticks: List[Tuple[float, float]]) -> bool:
    d = RU.CONFIG["data"]
    if len(ticks) < d["min_ticks_per_day"]:
        return False
    prices = [p for _, p in ticks]
    lo, hi = min(prices), max(prices)
    return lo > 0 and (hi - lo) / lo >= d["min_day_range_pct"]


def _load_days(store: Any, now: float) -> Dict[str, List[Tuple[float, float]]]:
    hit = _cache.get("days")
    if hit and now - hit[0] < CACHE_SECONDS:
        return hit[1]
    t0 = now - (LOOKBACK_DAYS + 20) * 86400
    with closing(store._conn()) as c:
        rows = c.execute("SELECT ts, price FROM ticks WHERE ts >= ? ORDER BY ts", (t0,)).fetchall()
    days: Dict[str, List[Tuple[float, float]]] = {}
    for ts, p in rows:
        days.setdefault(_day(ts), []).append((ts, p))
    # Holidays and frozen-feed days look like a flat line (or a handful of readings): leave them out of every
    # calculation. The newest day is kept while it is still filling up, if it has at least a few readings.
    latest = max(days) if days else None
    days = {d: v for d, v in days.items() if _real_day(v) or (d == latest and len(v) >= 5)}
    _cache["days"] = (now, days)
    return days


def _daily_sigma(closes: List[float]) -> Optional[float]:
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    return statistics.stdev(rets) if len(rets) >= MIN_DAYS_FOR_SIGMA else None


def _minute_sigma(prices: List[float]) -> float:
    rets = [math.log(b / a) for a, b in zip(prices, prices[1:]) if a > 0 and b > 0]
    if len(rets) < 10:
        return FALLBACK_MINUTE_SIGMA
    s = statistics.stdev(rets)
    return s if s > 0 else FALLBACK_MINUTE_SIGMA


def _wilson(k: int, n: int, z: float = 1.96) -> Tuple[float, float]:
    if n == 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (c - m) / d), min(1.0, (c + m) / d)


def _label(z: float) -> str:
    a = abs(z)
    if a < 1:
        return "normal"
    if a < 1.5:
        return "stretched"
    if a < 2:
        return "very stretched"
    return "extreme"


def stretch_now(days: Dict[str, List[Tuple[float, float]]]) -> Dict[str, Any]:
    names = sorted(days)
    if len(names) < 2:
        return {"available": False, "reason": "Needs at least two recorded days."}
    session = names[-1]
    prior = names[:-1][-LOOKBACK_DAYS:]
    closes = [days[d][-1][1] for d in prior]
    prev_close = closes[-1]
    ticks = days[session]
    price = ticks[-1][1]
    sigma = _daily_sigma(closes)
    source = "recent daily moves"
    if sigma is None:
        sigma = _minute_sigma([p for _, p in ticks]) * math.sqrt(MINUTES_PER_SESSION)
        source = "today's minute-to-minute moves (too little daily history yet)"
    if sigma <= 0 or prev_close <= 0 or price <= 0:
        return {"available": False, "reason": "Prices are not usable yet."}
    z = math.log(price / prev_close) / sigma
    return {
        "available": True, "session": session, "price": round(price, 2), "prev_close": round(prev_close, 2),
        "z": round(z, 2), "label": _label(z), "side": "above" if z >= 0 else "below",
        "sigma_pct": round(sigma * 100, 2), "source": source,
        "levels": [{"sigmas": k, "up": round(prev_close * math.exp(k * sigma), 2),
                    "down": round(prev_close * math.exp(-k * sigma), 2)} for k in (1.0, 1.5, 2.0)],
    }


def _verdict(k: int, n: int) -> str:
    lo, hi = _wilson(k, n)
    if n < MIN_DAYS_VERDICT:
        return "too few days to judge (need 20+)"
    if lo > 0.5:
        return "reversed more often than a coin flip"
    if hi < 0.5:
        return "kept going more often than a coin flip"
    return "no proof either way"


def stretch_backtest(days: Dict[str, List[Tuple[float, float]]]) -> Dict[str, Any]:
    names = sorted(days)
    closes = {d: days[d][-1][1] for d in names}
    per: Dict[str, List[int]] = {b[2]: [] for b in BUCKETS}     # one outcome per day, 1 = reversed
    used = 0
    for i, d in enumerate(names):
        prior = names[max(0, i - LOOKBACK_DAYS):i]
        if len(prior) < MIN_DAYS_FOR_SIGMA + 1:
            continue
        sigma = _daily_sigma([closes[x] for x in prior])
        if not sigma:
            continue
        used += 1
        prev = closes[prior[-1]]
        bymin: Dict[int, float] = {}
        for ts, p in days[d]:
            dt = datetime.fromtimestamp(ts, IST)
            bymin[dt.hour * 60 + dt.minute] = p

        def at(m: int) -> Optional[float]:
            for off in (0, -1, 1):
                v = bymin.get(m + off)
                if v is not None:
                    return v
            return None

        seen = set()
        for m in range(GRID_START, GRID_END + 1, GRID_STEP):
            p0, p1 = at(m), at(m + OUTCOME_MIN)
            if p0 is None or p1 is None or p0 <= 0 or p1 <= 0:
                continue
            z = math.log(p0 / prev) / sigma
            for lo, hi, name in BUCKETS:
                if lo <= abs(z) < hi and name not in seen:
                    seen.add(name)
                    move = math.log(p1 / p0)
                    if move != 0:
                        per[name].append(1 if move * z < 0 else 0)
    rows = []
    for lo, hi, name in BUCKETS:
        res = per[name]
        n, k = len(res), sum(res)
        low, high = _wilson(k, n)
        rows.append({"bucket": name, "days": n, "reversed": k,
                     "rate": round(k / n, 3) if n else None,
                     "low": round(low, 3), "high": round(high, 3), "verdict": _verdict(k, n)})
    return {"days_used": used, "outcome_minutes": OUTCOME_MIN, "rows": rows,
            "note": ("Each row counts one result per day: what price did 30 minutes after it first reached "
                     "that stretch level. 'Reversed' means it moved back toward the previous close. "
                     "A coin flip is 50%.")}


def stretch_report(store: Any, now: float) -> Dict[str, Any]:
    days = _load_days(store, now)
    return {"now": stretch_now(days), "backtest": stretch_backtest(days), "server_time": now}


def chart(store: Any, now: float, valid_from: float) -> Dict[str, Any]:
    days = _load_days(store, now)
    names = sorted(days)
    if not names:
        return {"session": None, "is_today": False, "ticks": [], "forecasts": [], "stretch": None,
                "server_time": now}
    session = names[-1]
    start = datetime.strptime(session, "%Y-%m-%d").replace(tzinfo=IST).timestamp()
    with closing(store._conn()) as c:
        cur = c.execute(
            "SELECT made_at, expires_at, horizon, direction, base, lo, hi, status, actual, inside "
            "FROM forecasts WHERE made_at >= ? AND made_at < ? AND made_at >= ? ORDER BY made_at",
            (start, start + 86400, valid_from))
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    out: List[Dict[str, Any]] = []
    for r in rows:
        direction = r["direction"] or "CALL"
        if r["status"] == "scored" and r["actual"] is not None:
            right = r["actual"] > r["base"] if direction == "CALL" else r["actual"] < r["base"]
            result = "right" if right else "wrong"
        else:
            result = "open" if r["status"] == "open" else "no_data"
        out.append({"made_at": r["made_at"], "expires_at": r["expires_at"], "horizon": r["horizon"],
                    "direction": direction, "base": r["base"], "lo": r["lo"], "hi": r["hi"],
                    "status": r["status"], "actual": r["actual"], "result": result,
                    "range_yes": bool(r["inside"]) if r["status"] == "scored" else None})
    return {"session": session, "is_today": session == _day(now),
            "ticks": [[round(ts), p] for ts, p in days[session]],
            "forecasts": out, "stretch": stretch_now(days), "server_time": now}


STALE_SAME = 3        # same price on this many readings in a row looks frozen (matches the recorder's guard)
LATE_SECONDS = 150    # no new price for this long during market hours = feed late


def feed_status(store: Any, now: float, market_open: bool) -> Dict[str, Any]:
    """One word on how healthy the price feed is: live, frozen, late, closed or no_data."""
    with closing(store._conn()) as c:
        rows = c.execute("SELECT ts, price FROM ticks ORDER BY ts DESC LIMIT ?", (STALE_SAME,)).fetchall()
    if not rows:
        return {"state": "no_data", "text": "No prices saved yet", "last_ts": None, "age_s": None}
    last_ts = rows[0][0]
    age = now - last_ts
    base = {"last_ts": last_ts, "age_s": round(age)}
    if not market_open:
        return {**base, "state": "closed", "text": "Market closed"}
    if age > LATE_SECONDS:
        return {**base, "state": "late", "text": f"No new price for {max(1, round(age / 60))} min"}
    if len(rows) == STALE_SAME and len({p for _, p in rows}) == 1:
        return {**base, "state": "frozen", "text": f"Price unchanged for {STALE_SAME} readings"}
    return {**base, "state": "live", "text": "Feed live"}
