"""Trade Desk home: one checklist, one verdict. Pure functions over numbers the server already has.

The verdict only says whether the frozen rules are met right now. It never predicts. Hard checks decide it
(session window, regime, option spread). Supporting checks are shown as ticks and counted, but they block
nothing until the paper test shows they help.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import rules as RU

SESSION_START, SESSION_END = 9 * 60 + 31, 15 * 60
STRETCH_CAUTION = 1.5


def _item(key: str, label: str, status: str, detail: str, hard: bool = False, short: str = "") -> Dict[str, Any]:
    return {"key": key, "label": label, "status": status, "detail": detail, "hard": hard, "short": short or detail}


def direction_for(price: float, hi: float, lo: float):
    """CALL if price is beyond the opening-range high by the buffer, PUT if beyond the low, else None."""
    c = RU.CONFIG["regime"]
    buf = max(c["buffer_min_pts"], c["buffer_ib_fraction"] * (hi - lo))
    return ("CALL" if price > hi + buf else "PUT" if price < lo - buf else None), buf


def _tick(v: float) -> float:
    return round(v / 0.05) * 0.05


def _move(pairs: List[Any], back: int) -> Optional[float]:
    if not pairs:
        return None
    last_m, last_p = pairs[-1]
    by = dict(pairs)
    for off in (0, -1, 1):
        v = by.get(last_m - back + off)
        if v is not None:
            return round(last_p - v, 1)
    return None


def build(ctx: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"rule_version": RU.RULE_VERSION, "items": [], "plan": None, "warnings": [], "direction": None,
                           "supporting": {"agree": 0, "total": 0}}
    price = ctx.get("price")
    orb = ctx.get("orb") or {}
    hi, lo = orb.get("high"), orb.get("low")
    out["market"] = {"price": price, "prev_close": ctx.get("prev_close"), "change_pts": ctx.get("change_pts"),
                     }
    out["levels"] = {"orb_high": hi, "orb_low": lo}
    if not ctx.get("market_open"):
        out.update({"state": "CLOSED", "headline": "The market is closed. The checklist runs from 9:31 AM to 3:00 PM on trading days."})
        return out
    if not ctx.get("feed_ok") or not price or not hi or not lo or hi <= lo:
        out.update({"state": "NO_DATA", "headline": "Waiting for a live price and the opening range. Nothing is judged until both are here."})
        return out

    minutes = ctx["minutes"]
    pairs = ctx.get("pairs") or []
    c = RU.CONFIG["regime"]
    direction, buf = direction_for(price, hi, lo)
    up_level, down_level = hi + buf, lo - buf
    out["levels"].update({"call_trigger": round(up_level, 1), "put_trigger": round(down_level, 1)})
    out["direction"] = direction
    reg = RU.classify(pairs, hi, lo)
    want = "IMBALANCED_UP" if direction == "CALL" else "IMBALANCED_DOWN"
    items: List[Dict[str, Any]] = []

    in_window = SESSION_START <= minutes <= SESSION_END
    items.append(_item("session", "Inside the trading window", "pass" if in_window else "fail",
                       "New setups run from 9:31 AM to 3:00 PM." if in_window else "Outside 9:31 AM to 3:00 PM, so no new setups.",
                       True, "it is outside the 9:31 AM to 3:00 PM window"))
    if direction is None:
        items.append(_item("regime", "Market regime", "info", f"Reads {reg['regime'].replace('_', ' ').lower()}. A breakout has not formed yet.", True))
        items.append(_item("accept", "Two closes beyond the opening range", "info", f"Needs two closes above {up_level:.0f} for a CALL or below {down_level:.0f} for a PUT."))
    else:
        ok = reg["regime"] == want
        why = ("the market is choppy" if reg["regime"] == "BALANCED_CHOP" else "the move is in between trend and chop" if reg["regime"] == "TRANSITION"
               else "there is not enough clean data" if reg["regime"] == "NO_DATA" else "the regime points the other way")
        items.append(_item("regime", "Market regime supports it", "pass" if ok else "fail",
                           f"Regime is {reg['regime'].replace('_', ' ').lower()}.", True, why))
        closes = [p for _, p in pairs[-2:]]
        acc = len(closes) == 2 and (all(x > up_level for x in closes) if direction == "CALL" else all(x < down_level for x in closes))
        items.append(_item("accept", "Two closes beyond the opening range", "pass" if acc else "fail",
                           f"Last two closes: {', '.join(f'{x:.1f}' for x in closes)}; level {(up_level if direction == 'CALL' else down_level):.1f}."))
    er = reg.get("er_15")
    if er is None:
        items.append(_item("straight", "Moving in a straight line", "na", "Not enough clean minute data yet."))
    else:
        items.append(_item("straight", "Moving in a straight line", "pass" if er >= c["er_trend"] else "fail",
                           f"Efficiency {er:.2f} (needs {c['er_trend']:.2f} or more; chop is below {c['er_chop']:.2f})."))

    supporting: List[Dict[str, Any]] = []
    m15, m30 = _move(pairs, 15), _move(pairs, 30)
    if direction is None or m15 is None or m30 is None:
        supporting.append(_item("momentum", "15 and 30 minute momentum agree", "info" if direction is None else "na",
                                f"Last 15 / 30 minutes: {m15 if m15 is not None else '—'} / {m30 if m30 is not None else '—'} pts."))
    else:
        sign = 1 if direction == "CALL" else -1
        n_ok = (m15 * sign > 0) + (m30 * sign > 0)
        supporting.append(_item("momentum", "15 and 30 minute momentum agree", "pass" if n_ok == 2 else "caution" if n_ok == 1 else "fail",
                                f"Last 15 / 30 minutes: {m15:+} / {m30:+} pts."))
    st = ctx.get("stretch")
    if st:
        z = st["z"]
        supporting.append(_item("stretch", "Not already stretched", "pass" if abs(z) < STRETCH_CAUTION else "caution",
                                f"{z:+.2f}σ from yesterday's close ({st['label']}). The stretch idea is still untested."))
    else:
        supporting.append(_item("stretch", "Not already stretched", "na", "Needs a few saved days to measure."))
    ibr = ctx.get("ib_ratio")
    ibc = RU.CONFIG["tags"]["ib_wide_ratio"]
    supporting.append(_item("range", "Opening range is not over-extended", "na" if ibr is None else "pass" if ibr <= ibc else "caution",
                            "Needs 5 saved days to compare." if ibr is None else f"{ibr:.2f}× the usual opening range (caution above {ibc})."))
    mid = RU.in_midday(minutes)
    supporting.append(_item("time", "Not in the midday lull", "caution" if mid else "pass",
                            "11:30 AM to 1:15 PM tends to be quiet and choppy." if mid else f"Time bucket: {RU.time_bucket(minutes).replace('_', ' ').title()}."))
    q = ctx.get("quote") or {}
    q_ok = bool(q) and q.get("status") == "ok"
    expiry_day = bool(q_ok and str(q.get("expiry")) == ctx.get("today"))
    gap = ctx.get("gap_flag")
    supporting.append(_item("event", "No expiry or gap day", "caution" if (expiry_day or gap) else "pass",
                            ("Expiry day: premiums can collapse fast. " if expiry_day else "") + ("Gap-open day: the opening range is less reliable." if gap else "") or "Neither expiry nor a large gap today."))
    nr4 = ctx.get("nr4")
    supporting.append(_item("quiet", "Quiet before the breakout", "na" if nr4 is None else "pass" if nr4 else "info",
                            "Not enough data." if nr4 is None else "Range narrowed before the move." if nr4 else "No narrowing before the move (tag only)."))

    sp = RU.spread_pct(q.get("bid"), q.get("ask"), q.get("ltp")) if q_ok else None
    if direction is None:
        spread_item = _item("spread", "Option spread is tight", "info", "Checked once a CALL or PUT direction exists.", True)
    elif sp is None:
        spread_item = _item("spread", "Option spread is tight", "na", "Option quote not available right now; check the premium by hand.", True)
    else:
        lim = RU.CONFIG["gates"]["spread_max_pct"]
        spread_item = _item("spread", "Option spread is tight", "pass" if sp <= lim else "fail",
                            f"Spread is {sp * 100:.2f}% of the premium (limit {lim * 100:.1f}%).", True, "the option spread is too wide")
    items.append(spread_item)
    items.extend(supporting)
    out["items"] = items
    applicable = [s for s in supporting if s["status"] in ("pass", "caution", "fail")]
    out["supporting"] = {"agree": sum(1 for s in applicable if s["status"] == "pass"), "total": len(applicable)}
    # Setup quality: how many supporting checks agree, as one reading. Information only, never a filter.
    agree, total = out["supporting"]["agree"], out["supporting"]["total"]
    frac = agree / total if total else 0.0
    label = "Strong" if frac >= 0.75 else "Fair" if frac >= 0.5 else "Weak" if total else "Not available"
    out["quality"] = {"agree": agree, "total": total, "label": label,
                      "note": "How many supporting checks agree. It informs you; it never blocks a setup."}
    # Trend read: direction of the move, only when the price is moving in a straight line (efficiency).
    er_t = reg.get("er_15")
    if er_t is None or m30 is None:
        out["trend"] = {"label": "Not enough data", "efficiency": None, "note": "Needs a few more minutes of prices."}
    elif er_t >= RU.CONFIG["regime"]["er_trend"]:
        out["trend"] = {"label": "Uptrend" if m30 > 0 else "Downtrend" if m30 < 0 else "Flat",
                        "efficiency": round(er_t, 2), "note": "Straight-line move: efficiency at or above the trend level."}
    elif er_t < RU.CONFIG["regime"]["er_chop"]:
        out["trend"] = {"label": "Sideways (choppy)", "efficiency": round(er_t, 2), "note": "Zig-zag move: no clear direction yet."}
    else:
        out["trend"] = {"label": "Mixed", "efficiency": round(er_t, 2), "note": "Between trend and chop. Wait for clarity."}

    hard_fail = [i for i in items if i["hard"] and i["status"] == "fail"]
    if direction is None:
        out.update({"state": "WAIT", "headline": f"WAIT. Price {price:.1f} is inside the opening range ({lo:.0f} to {hi:.0f}). "
                    f"A CALL needs two closes above {up_level:.0f}; a PUT needs two closes below {down_level:.0f}."})
    elif hard_fail:
        out.update({"state": "NO_TRADE", "headline": f"NO TRADE. Price is {'above' if direction == 'CALL' else 'below'} the range, but "
                    + " and ".join(i["short"] for i in hard_fail) + "."})
    else:
        out.update({"state": f"SETUP_{direction}", "headline": f"{direction} SETUP. The frozen rules are met right now. "
                    f"{out['supporting']['agree']} of {out['supporting']['total']} supporting checks agree."})
        plan: Dict[str, Any] = {"direction": direction, "invalidation": round(hi if direction == "CALL" else lo, 1), "ranges": ctx.get("ranges") or []}
        if q_ok and float(q.get("ask") or 0) > 0:
            lot = int(q.get("lot_size") or 65)
            entry = _tick(float(q["ask"]))
            stop, target = _tick(entry * 0.9), _tick(entry * 1.15)
            loss, gain = -RU.net_pnl(entry, stop, lot), RU.net_pnl(entry, target, lot)
            be = entry
            for _ in range(3):
                be = entry + RU.charges(entry * lot, be * lot)["total"] / lot
            plan.update({"symbol": q.get("tradingsymbol"), "expiry": str(q.get("expiry")), "lot": lot, "entry": round(entry, 2),
                         "stop": round(stop, 2), "target": round(target, 2), "loss_at_stop": round(loss), "gain_at_target": round(gain),
                         "reward_to_risk_after_charges": round(gain / loss, 2) if loss > 0 else None,
                         "breakeven_exit": round(_tick(be + 0.049), 2), "charges_round_trip": round(RU.charges(entry * lot, entry * lot)["total"])})
        out["plan"] = plan

    w = out["warnings"]
    w.append("Time decay works against option buyers: if price stalls, the premium shrinks even without hitting the stop.")
    if out["state"].startswith("SETUP"):
        w.append(f"Exit if two 1-minute closes come back {'below' if direction == 'CALL' else 'above'} {out['plan']['invalidation']:.0f} (the opening-range level). The premium stop is only a safety net.")
    if mid:
        w.append("Midday lull: signals here have been tagged but not trusted.")
    if expiry_day:
        w.append("Expiry day: small NIFTY moves cause violent premium swings.")
    if gap:
        w.append("Gap-open day: the opening range is less meaningful.")
    track = ctx.get("track") or {}
    if track.get("sample_status") == "SAMPLE_TOO_SMALL":
        w.append(f"Only {track.get('graded_n', 0)} graded setups so far under this rule version. {track.get('needed', 100)} are needed before any result means much.")
    return out
