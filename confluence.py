"""
NOVAFORGE confluence engine. New file; no existing file needs to change to import it.

What it does
- Takes today's 1-minute candles plus the ORB high/low and gives 7 indicator votes.
- Says CALL / PUT / NO CLEAR LEAN, with a plain reason for every vote.
- Builds a 10-minute projection (centre line + band) and tracks it GREEN / AMBER / RED.

What it is NOT
- Not a prediction engine. Indicators agreeing is not a probability of being right,
  and most of these votes are built from the same price data, so they fail together.
- Every number in SETTINGS is a starting guess. Log the output, score it on the
  Report Card, and do not tune it on a few days of data.

Volume note: index candles from Angel usually carry no volume. When total volume is
zero, "VWAP" falls back to a plain session average of typical price and says so.
"""
import math
import re
from datetime import datetime

SETTINGS = {
    "orb_buffer_pts": 5,          # same 5-point buffer as the signal panel
    "vwap_buffer_pct": 0.01,      # price must be 0.01% beyond the line to count
    "ema_fast": 9,
    "ema_slow": 21,
    "ema_sep_pct": 0.003,         # ignore EMA gaps smaller than this
    "rsi_period": 14,
    "rsi_up": 55,
    "rsi_down": 45,
    "st_atr_period": 10,          # Supertrend on 5-minute candles
    "st_mult": 3.0,
    "momentum_minutes": 15,       # same lookback as the existing direction rule
    "er_window": 30,              # trend-strength window (minutes)
    "er_chop_below": 0.25,        # below this the market is treated as choppy
    "min_agree": 5,               # votes needed (of 7) to show a CALL or PUT lean
    "min_votes_available": 5,     # need at least this many votes with enough data
    "tilt_sigma": 0.15,           # display-only tilt of the projected line (arbitrary)
    "default_sigma_pct_per_min": 0.05,
}


# ----------------------------------------------------------------- data helpers
def candles_from_angel(rows):
    """Angel getCandleData rows: [timestamp, open, high, low, close, volume]."""
    out = []
    for r in rows:
        ts = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", str(r[0]))
        out.append({
            "t": datetime.fromisoformat(ts),
            "o": float(r[1]), "h": float(r[2]), "l": float(r[3]), "c": float(r[4]),
            "v": float(r[5]) if len(r) > 5 and r[5] is not None else 0.0,
        })
    return out


def _ema(values, n):
    if len(values) < n:
        return None
    a = 2.0 / (n + 1)
    e = sum(values[:n]) / n
    for v in values[n:]:
        e = v * a + e * (1 - a)
    return e


def _rsi(closes, n):
    if len(closes) < n + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    ag = sum(gains[:n]) / n
    al = sum(losses[:n]) / n
    for i in range(n, len(gains)):
        ag = (ag * (n - 1) + gains[i]) / n
        al = (al * (n - 1) + losses[i]) / n
    if al == 0:
        return 100.0 if ag > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + ag / al)


def _session_average(candles):
    total_v = sum(c["v"] for c in candles)
    num = den = 0.0
    for c in candles:
        w = c["v"] if total_v > 0 else 1.0
        num += ((c["h"] + c["l"] + c["c"]) / 3.0) * w
        den += w
    if den == 0:
        return None, "none"
    return num / den, ("VWAP" if total_v > 0 else "session average (no volume data)")


def _resample_5m(candles):
    buckets, order = {}, []
    for c in candles:
        t = c["t"]
        key = t.replace(minute=t.minute - t.minute % 5, second=0, microsecond=0)
        if key not in buckets:
            buckets[key] = {"t": key, "o": c["o"], "h": c["h"], "l": c["l"],
                            "c": c["c"], "v": c["v"], "last_min": t.minute}
            order.append(key)
        else:
            b = buckets[key]
            b["h"] = max(b["h"], c["h"])
            b["l"] = min(b["l"], c["l"])
            b["c"] = c["c"]
            b["v"] += c["v"]
            b["last_min"] = t.minute
    out = [buckets[k] for k in order]
    if out and out[-1]["last_min"] % 5 != 4:   # drop the 5-minute candle still forming
        out = out[:-1]
    return out


def _supertrend(c5, period, mult):
    """Returns (direction, line) with direction +1 up / -1 down, or (None, None)."""
    n = len(c5)
    if n < period + 2:
        return None, None
    trs = []
    for i in range(n):
        if i == 0:
            trs.append(c5[i]["h"] - c5[i]["l"])
        else:
            pc = c5[i - 1]["c"]
            trs.append(max(c5[i]["h"] - c5[i]["l"], abs(c5[i]["h"] - pc), abs(c5[i]["l"] - pc)))
    atr = [None] * n
    atr[period - 1] = sum(trs[:period]) / period
    for i in range(period, n):
        atr[i] = (atr[i - 1] * (period - 1) + trs[i]) / period
    fub, flb, dirs = [None] * n, [None] * n, [None] * n
    for i in range(period - 1, n):
        hl2 = (c5[i]["h"] + c5[i]["l"]) / 2.0
        bub, blb = hl2 + mult * atr[i], hl2 - mult * atr[i]
        if i == period - 1:
            fub[i], flb[i] = bub, blb
            dirs[i] = 1 if c5[i]["c"] >= hl2 else -1
            continue
        pc = c5[i - 1]["c"]
        fub[i] = bub if (bub < fub[i - 1] or pc > fub[i - 1]) else fub[i - 1]
        flb[i] = blb if (blb > flb[i - 1] or pc < flb[i - 1]) else flb[i - 1]
        if dirs[i - 1] == 1:
            dirs[i] = -1 if c5[i]["c"] < flb[i] else 1
        else:
            dirs[i] = 1 if c5[i]["c"] > fub[i] else -1
    d = dirs[-1]
    return d, (flb[-1] if d == 1 else fub[-1])


def _efficiency_ratio(closes, window):
    """Kaufman efficiency ratio: 1 = straight line, near 0 = going nowhere (chop)."""
    if len(closes) <= window:
        return None
    seg = closes[-(window + 1):]
    net = abs(seg[-1] - seg[0])
    path = sum(abs(seg[i] - seg[i - 1]) for i in range(1, len(seg)))
    return 0.0 if path == 0 else net / path


def _sigma_per_min(closes, default):
    rets = [(closes[i] / closes[i - 1]) - 1.0 for i in range(1, len(closes)) if closes[i - 1]]
    if len(rets) < 10:
        return default
    m = sum(rets) / len(rets)
    var = sum((r - m) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var) or default


def _vote(name, v, reason):
    return {"name": name, "vote": v, "reason": reason}


def _empty(reason, price=None):
    return {"time": None, "price": price, "lean": "NO CLEAR LEAN", "agree": 0, "available": 0,
            "up": 0, "down": 0, "neutral": 0, "trend_strength": None, "chop": False,
            "votes": [], "reasons": [reason], "cancel_level": None, "vwap": None,
            "vwap_kind": "none", "note": "Indicators agreeing is not a probability of being right."}


# --------------------------------------------------------------------- the votes
def analyse(candles, orb_high=None, orb_low=None, settings=None):
    s = dict(SETTINGS)
    if settings:
        s.update(settings)
    if len(candles) < 2:
        return _empty("No candles yet.")

    closes = [c["c"] for c in candles]
    price = closes[-1]
    c5 = _resample_5m(candles)
    votes = []

    # 1. Opening range
    if orb_high is None or orb_low is None:
        votes.append(_vote("ORB", None, "ORB levels not set yet."))
    elif price > orb_high + s["orb_buffer_pts"]:
        votes.append(_vote("ORB", 1, f"Price is above the ORB high {orb_high:.1f} plus buffer."))
    elif price < orb_low - s["orb_buffer_pts"]:
        votes.append(_vote("ORB", -1, f"Price is below the ORB low {orb_low:.1f} minus buffer."))
    else:
        votes.append(_vote("ORB", 0, "Price is still inside the opening range."))

    # 2. VWAP (or session average when there is no volume)
    avg, kind = _session_average(candles)
    if avg is None:
        votes.append(_vote("VWAP", None, "No data for the session average."))
    else:
        buf = avg * s["vwap_buffer_pct"] / 100.0
        if price > avg + buf:
            votes.append(_vote("VWAP", 1, f"Price is above the {kind} {avg:.1f}."))
        elif price < avg - buf:
            votes.append(_vote("VWAP", -1, f"Price is below the {kind} {avg:.1f}."))
        else:
            votes.append(_vote("VWAP", 0, f"Price is sitting on the {kind} {avg:.1f}."))

    # 3. EMA trend (1-minute closes)
    ef, es = _ema(closes, s["ema_fast"]), _ema(closes, s["ema_slow"])
    if ef is None or es is None:
        votes.append(_vote("EMA", None, f"Needs {s['ema_slow']} minutes of candles."))
    else:
        sep = (ef - es) / es * 100.0
        if sep > s["ema_sep_pct"]:
            votes.append(_vote("EMA", 1, f"Fast EMA {s['ema_fast']} is above slow EMA {s['ema_slow']}."))
        elif sep < -s["ema_sep_pct"]:
            votes.append(_vote("EMA", -1, f"Fast EMA {s['ema_fast']} is below slow EMA {s['ema_slow']}."))
        else:
            votes.append(_vote("EMA", 0, "The two EMAs are flat against each other."))

    # 4. Structure (last 3 completed 5-minute candles)
    if len(c5) < 3:
        votes.append(_vote("Structure", None, "Needs 3 completed 5-minute candles."))
    else:
        a, b, c = c5[-3], c5[-2], c5[-1]
        if a["h"] < b["h"] < c["h"] and a["l"] < b["l"] < c["l"]:
            votes.append(_vote("Structure", 1, "Higher highs and higher lows on the 5-minute chart."))
        elif a["h"] > b["h"] > c["h"] and a["l"] > b["l"] > c["l"]:
            votes.append(_vote("Structure", -1, "Lower highs and lower lows on the 5-minute chart."))
        else:
            votes.append(_vote("Structure", 0, "No clean sequence of highs and lows."))

    # 5. Supertrend (5-minute)
    st_dir, st_line = _supertrend(c5, s["st_atr_period"], s["st_mult"])
    if st_dir is None:
        votes.append(_vote("Supertrend", None, "Needs about 60 minutes of candles."))
    elif st_dir == 1:
        votes.append(_vote("Supertrend", 1, f"Supertrend is up, support line near {st_line:.1f}."))
    else:
        votes.append(_vote("Supertrend", -1, f"Supertrend is down, resistance line near {st_line:.1f}."))

    # 6. RSI
    r = _rsi(closes, s["rsi_period"])
    if r is None:
        votes.append(_vote("RSI", None, f"Needs {s['rsi_period'] + 1} minutes of candles."))
    elif r >= s["rsi_up"]:
        votes.append(_vote("RSI", 1, f"RSI {r:.0f} shows upward momentum."))
    elif r <= s["rsi_down"]:
        votes.append(_vote("RSI", -1, f"RSI {r:.0f} shows downward momentum."))
    else:
        votes.append(_vote("RSI", 0, f"RSI {r:.0f} is in the middle zone."))

    # 7. Momentum (same idea as the existing direction rule)
    m = s["momentum_minutes"]
    if len(closes) <= m:
        votes.append(_vote("Momentum", None, f"Needs {m} minutes of candles."))
    else:
        d = price - closes[-1 - m]
        if d > 0:
            votes.append(_vote("Momentum", 1, f"Price is {d:.1f} points higher than {m} minutes ago."))
        elif d < 0:
            votes.append(_vote("Momentum", -1, f"Price is {abs(d):.1f} points lower than {m} minutes ago."))
        else:
            votes.append(_vote("Momentum", 0, f"Price is unchanged from {m} minutes ago."))

    avail = [v for v in votes if v["vote"] is not None]
    up = sum(1 for v in avail if v["vote"] == 1)
    down = sum(1 for v in avail if v["vote"] == -1)
    neutral = len(avail) - up - down

    er = _efficiency_ratio(closes, s["er_window"])
    chop = er is not None and er < s["er_chop_below"]

    lean, reasons = "NO CLEAR LEAN", []
    if len(avail) < s["min_votes_available"]:
        reasons.append(f"Only {len(avail)} of 7 votes have enough candles yet.")
    elif chop:
        reasons.append(f"Market is choppy (trend strength {er:.2f}). Waiting is the right call.")
    elif up >= s["min_agree"]:
        lean = "CALL"
    elif down >= s["min_agree"]:
        lean = "PUT"
    else:
        reasons.append(f"Votes are split: {up} up, {down} down, {neutral} neutral.")

    cancel = None
    if lean == "CALL":
        levels = [x for x in (orb_high, avg) if x is not None]
        cancel = round(max(levels), 1) if levels else None
    elif lean == "PUT":
        levels = [x for x in (orb_low, avg) if x is not None]
        cancel = round(min(levels), 1) if levels else None

    agree = up if lean == "CALL" else down if lean == "PUT" else max(up, down)
    return {
        "time": candles[-1]["t"].isoformat(), "price": price, "lean": lean,
        "agree": agree, "available": len(avail), "up": up, "down": down, "neutral": neutral,
        "trend_strength": None if er is None else round(er, 3), "chop": chop,
        "votes": votes, "reasons": reasons, "cancel_level": cancel,
        "vwap": None if avg is None else round(avg, 1), "vwap_kind": kind,
        "note": "Indicators agreeing is not a probability of being right.",
    }


# ------------------------------------------------- projection and its live tracker
def projection(candles, lean, minutes=10, settings=None):
    """Centre line plus an 80% band for the next minutes. The tilt is display-only."""
    s = dict(SETTINGS)
    if settings:
        s.update(settings)
    closes = [c["c"] for c in candles]
    price = closes[-1]
    sig = _sigma_per_min(closes[-61:], s["default_sigma_pct_per_min"] / 100.0)
    d = 1 if lean == "CALL" else -1 if lean == "PUT" else 0
    pts = []
    for t in range(1, minutes + 1):
        sd = sig * math.sqrt(t) * price
        half = 1.2816 * sd
        centre = price + d * s["tilt_sigma"] * sd
        pts.append({"minute": t, "centre": round(centre, 1),
                    "lo": round(centre - half, 1), "hi": round(centre + half, 1)})
    return {"start_price": price, "start_time": candles[-1]["t"].isoformat(),
            "lean": lean, "points": pts}


def tracking(proj, price_now, now=None, current_lean=None):
    """GREEN = following, AMBER = weakening, RED = failed, NEUTRAL = nothing to track."""
    lean = proj["lean"]
    if lean not in ("CALL", "PUT"):
        return {"status": "NEUTRAL", "reason": "No clear lean, so there is no prediction to track."}
    start = datetime.fromisoformat(proj["start_time"])
    now = now or datetime.now(start.tzinfo)
    mins = max(1, int((now - start).total_seconds() // 60))
    pts = proj["points"]
    if mins > len(pts):
        return {"status": "DONE", "reason": "Projection window is over; it is scored on the Report Card."}
    p = pts[mins - 1]
    moved = price_now - proj["start_price"]
    band = {"lo": p["lo"], "hi": p["hi"], "centre": p["centre"], "minute": mins}

    if price_now < p["lo"]:
        return {"status": "RED", "band": band,
                "reason": f"Price {price_now:.1f} fell below the lower band {p['lo']:.1f}."}
    if price_now > p["hi"]:
        return {"status": "RED", "band": band,
                "reason": f"Price {price_now:.1f} jumped above the upper band {p['hi']:.1f}."}
    if current_lean and current_lean in ("CALL", "PUT") and current_lean != lean:
        return {"status": "RED", "band": band,
                "reason": f"Indicator votes flipped from {lean} to {current_lean}."}
    if current_lean == "NO CLEAR LEAN":
        return {"status": "AMBER", "band": band,
                "reason": "Indicators no longer agree. The view is weakening."}
    if (lean == "CALL" and moved < 0) or (lean == "PUT" and moved > 0):
        return {"status": "AMBER", "band": band,
                "reason": "Price is inside the band but on the wrong side of the start price."}
    return {"status": "GREEN", "band": band,
            "reason": "Price is inside the band and moving the way the view said."}
