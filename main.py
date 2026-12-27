"""NOVAFORGE backend (Railway).

Health check, live index prices (/snapshot via Angel SmartAPI), risk guard, edge report,
vault and AI helper. Protected routes need the X-API-Key header.
"""
import hmac
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from risk import RiskGuard
from edge import summarize
from vault import Vault
import ask
from angel_bridge import AngelBridge
from sessions import SessionStore, SESSION_HOURS
from journal_store import Journal
from forecast import ForecastStore, HORIZONS, Z_80, make_band, direction_from_prices, summarize as summarize_forecasts
from signals import SignalLog
import option_lookup as OL
from datetime import datetime as _dt
import report as R
import chartdata as CD
import alerts as AL
import alerts_b as AB
import idea as IDEA
import rules as RU
import shadow as SH
import sensex as SX
import desk as DK
import candles as CS
import backtest as BT
from fastapi.responses import Response

IST = timezone(timedelta(hours=5, minutes=30))
API_KEY = os.environ.get("NOVA_API_KEY", "")
CAPITAL = float(os.environ.get("NOVA_CAPITAL", "150000"))
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get(
    "NOVA_ALLOWED_ORIGINS", "https://novaforges.in,https://www.novaforges.in").split(",") if o.strip()]

app = FastAPI(title="nova-api", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(CORSMiddleware, allow_origins=ALLOWED_ORIGINS,
                   allow_methods=["GET", "POST"], allow_headers=["Content-Type", "X-API-Key", "Authorization"])

guard = RiskGuard(capital=CAPITAL)
bridge = AngelBridge()
sessions = SessionStore()
vault = Vault()
journal = Journal()
forecasts = ForecastStore()
signal_log = SignalLog(forecasts)
alerter = AL.AlertBot()
alerterB = AB.AlertBotB()
shadow = SH.ShadowLog(forecasts)
sensex_store = SX.SensexStore(forecasts)
sensex_alerter = SX.SensexAlertBot()
candle_store = CS.CandleStore(forecasts)


def _candle_api():
    with bridge._lock:
        bridge._ensure_session()
        return bridge._api


backfiller = CS.Backfiller(candle_store, _candle_api, lambda: _market_open_now(datetime.now(IST)))

# Data-quality settings. Predictions before VALID_FROM came from a feed that could freeze,
# so they are excluded from every report.
VALID_FROM_TS = _dt.fromisoformat(os.environ.get("NOVA_VALID_FROM", "2026-10-19T00:00:00") + "+05:30").timestamp()
STALE_READINGS = 2       # same price for this many minute readings = feed frozen
CLOSE_MIN = 15 * 60 + 30 # a prediction must finish before the close
review_budget = R.ReviewBudget(os.path.join(os.environ.get("DATA_DIR", "./data"), "nova_forecast.db"))


def _market_open_now(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return 9 * 60 + 15 <= minutes <= 15 * 60 + 30


_quote_cache: dict = {}
_latest: dict = {}                       # newest price, opening range and SENSEX price, saved by the recorder every minute
_sx_orb_cache: dict = {"ts": 0.0, "v": None}


def _get_quote(strike: int, side: str, max_age: float = 20.0):
    """Option quote for a strike, cached for a few seconds so one minute never makes the same call twice."""
    key = (strike, side)
    hit = _quote_cache.get(key)
    if hit and time.time() - hit[0] <= max_age:
        return hit[1]
    if not _master_cache["rows"]:
        return None
    with bridge._lock:
        bridge._ensure_session()
        api = bridge._api
    q = OL.get_option_quote(api, _master_cache["rows"], strike, side, datetime.now(IST).date())
    _quote_cache[key] = (time.time(), q)
    return q


def _atm_quote(direction: str, price: float):
    strike = int(round(price / 50.0) * 50)
    return strike, _get_quote(strike, direction)


def _today_pairs(ts: float, now) -> list:
    """(minute of day, last price in that minute) for today, in time order."""
    start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    by: dict = {}
    for t, x in forecasts.ticks_between(start, ts):
        dt = datetime.fromtimestamp(t, IST)
        by[dt.hour * 60 + dt.minute] = x
    return sorted(by.items())


def _alert_gate(direction: str, price: float, ts: float, now, orb: dict):
    """Regime gate and spread gate for the Telegram alert. Returns (allowed, reason)."""
    reg = RU.classify(_today_pairs(ts, now), orb["high"], orb["low"])
    want = "IMBALANCED_UP" if direction == "CALL" else "IMBALANCED_DOWN"
    if reg["regime"] != want:
        return False, reg["regime"]
    try:
        _, q = _atm_quote(direction, price)
        sp = RU.spread_pct(q.get("bid"), q.get("ask"), q.get("ltp")) if q and q.get("status") == "ok" else None
    except Exception as e:
        print(f"[gate] quote {type(e).__name__}", flush=True)
        sp = None
    if sp is not None and sp > RU.CONFIG["gates"]["spread_max_pct"]:
        return False, "SPREAD_GATE"
    return True, ""


def _tag_signal(sid: int, ts: float, price: float, now, orb: dict, snap: dict) -> None:
    """Save the regime, tags, option quote and pass/block decision on the raw signal row. Never changes the row's
    direction or timing. The caller wraps this in try/except so a failure only means an untagged row."""
    row = shadow.get_signal(sid)
    if not row:
        return
    direction = row["direction"]
    minutes = now.hour * 60 + now.minute
    today = now.strftime("%Y-%m-%d")
    pairs = _today_pairs(ts, now)
    reg = RU.classify(pairs, orb["high"], orb["low"])
    tags = {"rule_version": RU.RULE_VERSION, "regime": reg["regime"], "er_15": reg["er_15"],
            "ib_high": orb["high"], "ib_low": orb["low"], "ib_width": reg["ib_width"],
            "time_bucket": RU.time_bucket(minutes), "in_midday": 1 if RU.in_midday(minutes) else 0,
            "pre_breakout_nr4": RU.nr4_tag(dict(pairs), minutes)}
    days = CD._load_days(forecasts, ts)
    prior = [d for d in sorted(days) if d < today]
    widths = [w for w in (RU.ib_width_from_ticks(days[d]) for d in prior) if w]
    tags["ib_ratio"] = RU.ib_ratio(reg["ib_width"], widths)
    tags["gap_flag"] = RU.gap_tag(pairs[0][1] if pairs else None, days[prior[-1]][-1][1] if prior else None)
    try:   # SENSEX confirmation: is SENSEX also outside its own opening range, in the same direction?
        sx = float((snap.get("ltp") or {}).get("SENSEX") or 0)
        time.sleep(1.1)     # stay clear of the 1 request per second limit
        so = bridge.orb("SENSEX")
        if sx > 0 and so.get("status") == "ok":
            tags["sensex_aligned"] = 1 if ((direction == "CALL" and sx > so["high"]) or (direction == "PUT" and sx < so["low"])) else 0
    except Exception as e:
        print(f"[tag] sensex {type(e).__name__}", flush=True)
    spread = None
    strike = None
    try:
        time.sleep(1.1)
        strike, q = _atm_quote(direction, price)
        if q and q.get("status") == "ok":
            spread = RU.spread_pct(q.get("bid"), q.get("ask"), q.get("ltp"))
            tags.update({"opt_symbol": q.get("tradingsymbol"), "opt_expiry": str(q.get("expiry")),
                         "opt_lot": int(q.get("lot_size") or 0) or None, "opt_entry_ask": q.get("ask"),
                         "opt_entry_bid": q.get("bid"), "opt_entry_ltp": q.get("ltp"), "opt_entry_oi": q.get("oi"),
                         "opt_spread_pct": spread, "is_expiry_day": 1 if str(q.get("expiry")) == today else 0})
        else:
            strike = None
    except Exception as e:
        print(f"[tag] option {type(e).__name__}", flush=True)
    status, why = RU.decide(direction, reg["regime"], spread, shadow.last_passed_ts(direction, ts), ts)
    tags["status"], tags["blocked_reason"] = status, why
    shadow.set_tags(sid, tags)
    if strike and status != "COOLDOWN_SKIPPED":
        shadow.schedule_quotes(sid, ts, strike, direction)


def _resolve_quotes(now_ts: float) -> None:
    """Take the scheduled +5, +10, +15 and +30 minute option snapshots that are due (a few per minute at most)."""
    shadow.expire_old(now_ts)
    for r in shadow.due_quotes(now_ts, RU.CONFIG["quotes"]["max_per_minute"]):
        try:
            shadow.finish_quote(r, _get_quote(r["strike"], r["side"], max_age=15.0))
        except Exception as e:
            print(f"[snapshot] {type(e).__name__}", flush=True)
            shadow.finish_quote(r, None)
        time.sleep(1.1)


def _sensex_orb():
    """SENSEX opening range, asked from the broker at most once every 5 minutes."""
    if _sx_orb_cache["v"] and time.time() - _sx_orb_cache["ts"] < 300:
        return _sx_orb_cache["v"]
    o = bridge.orb("SENSEX")
    if o.get("status") == "ok":
        _sx_orb_cache.update(ts=time.time(), v={"high": float(o["high"]), "low": float(o["low"])})
    return _sx_orb_cache["v"]


def _build_desk() -> dict:
    """The Trade Desk checklist and verdict, from what the recorder already saved plus one cached option quote."""
    now = datetime.now(IST)
    ts = time.time()
    st = dict(_latest)
    minutes = now.hour * 60 + now.minute
    today = now.strftime("%Y-%m-%d")
    ctx = {"market_open": _market_open_now(now), "minutes": minutes, "today": today, "price": st.get("price"), "orb": st.get("orb"),
           "feed_ok": bool(st) and ts - st.get("ts", 0) <= 180 and not st.get("stale")}
    track = None
    try:
        tr = shadow.summary()
        h30 = tr["horizons"]["30"]["passed"]
        track = {"passed_n": tr["by_status"].get("PASSED", 0), "blocked_n": tr["by_status"].get("BLOCKED_SHADOW", 0),
                 "skipped_n": tr["by_status"].get("COOLDOWN_SKIPPED", 0), "graded_n": h30["n"], "needed": tr["independent_needed"],
                 "sample_status": h30["sample_status"], "mean_net_pnl_30m": h30["mean_net_pnl"], "ci_low": h30["ci_low"],
                 "ci_high": h30["ci_high"], "edge": h30["edge"], "rule_version": tr["rule_version"]}
    except Exception as e:
        print(f"[desk] track {type(e).__name__}", flush=True)
    ctx["track"] = track
    if ctx["market_open"] and ctx["feed_ok"] and ctx["orb"]:
        price = float(ctx["price"])
        hi, lo = ctx["orb"]["high"], ctx["orb"]["low"]
        pairs = _today_pairs(ts, now)
        days = CD._load_days(forecasts, ts)
        prior = [d for d in sorted(days) if d < today]
        prev_close = days[prior[-1]][-1][1] if prior else None
        stretch = CD.stretch_now(days)
        widths = [w for w in (RU.ib_width_from_ticks(days[d]) for d in prior) if w]
        sxp = float(st.get("sx") or 0)
        try:
            so = _sensex_orb()
        except Exception as e:
            print(f"[desk] sensex {type(e).__name__}", flush=True)
            so = None
        direction, _ = DK.direction_for(price, hi, lo)
        quote = None
        if direction:
            try:
                quote = _get_quote(int(round(price / 50.0) * 50), direction, max_age=45.0)
            except Exception as e:
                print(f"[desk] quote {type(e).__name__}", flush=True)
        recent = [x for _, x in forecasts.ticks_between(ts - 3600, ts)]
        ranges = []
        for h in (5, 10):
            b = make_band(price, recent, h)
            half = (b["hi"] - b["lo"]) / 2 / Z_80
            ranges.append({"minutes": h, "low": b["lo"], "high": b["hi"],
                           "lean": round(price + half if direction == "CALL" else price - half, 1) if direction else None})
        ctx.update({"pairs": pairs, "prev_close": prev_close, "change_pts": round(price - prev_close, 1) if prev_close else None,
                    "stretch": {"z": stretch["z"], "label": stretch["label"]} if stretch.get("available") else None,
                    "ib_ratio": RU.ib_ratio(hi - lo, widths), "gap_flag": RU.gap_tag(pairs[0][1] if pairs else None, prev_close),
                    "nr4": RU.nr4_tag(dict(pairs), minutes), "quote": quote, "ranges": ranges,
                    "sx": {"price": sxp or None, "high": so["high"] if so else None, "low": so["low"] if so else None}})
    out = DK.build(ctx)
    out["track"] = track
    return out


def _alert_extra(direction: str, price: float, ts: float) -> str:
    """Extra lines for the Telegram alert: likely ranges from recent moves, and an option idea by the standing rules
    (stop 10% below, target 15% above). Estimates only, never a promise."""
    parts = []
    try:
        recent = [x for _, x in forecasts.ticks_between(ts - 3600, ts)]
        rows = []
        for h in (5, 10):
            b = make_band(price, recent, h)
            half = (b["hi"] - b["lo"]) / 2 / Z_80
            lean = price + half if direction == "CALL" else price - half
            rows.append(f"Next {h} min: {b['lo']:.0f} to {b['hi']:.0f}, leaning {'up' if direction == 'CALL' else 'down'} toward about {lean:.0f}")
        parts.append("Likely range, from recent moves (80% of the time):\n" + "\n".join(rows))
    except Exception as e:
        print(f"[alert] range {type(e).__name__}", flush=True)
    try:
        strike, q = _atm_quote(direction, price)
        ask = float((q or {}).get("ask") or (q or {}).get("ltp") or 0)
        if q and q.get("status") == "ok" and ask > 0:
            tick = lambda v: round(v / 0.05) * 0.05
            entry, stop, target = tick(ask), tick(ask * 0.9), tick(ask * 1.15)
            lot = int(q.get("lot_size") or 65)
            limit = round(ask * 1.03 / 0.05) * 0.05            # do not chase: skip if the option is more than 3% above this
            valid = datetime.fromtimestamp(ts + 120, IST).strftime("%I:%M %p").lstrip("0")
            parts.append(f"Option idea: ATM {strike} {direction} (expiry {q.get('expiry')})\n"
                         f"Buy about {entry:.2f} (ask) · Stop {stop:.2f} (−10%) · Target {target:.2f} (+15%)\n"
                         f"Per lot ({lot}): loss at stop about ₹{(entry - stop) * lot:,.0f}, gain at target about ₹{(target - entry) * lot:,.0f}\n"
                         f"Do not chase: skip if the option is above {limit:.2f} when you order.\n"
                         f"Valid until {valid} only. Skip if it is late.")
        else:
            parts.append("Option price not available right now. Use the Premium check in the Trade Log tab.")
    except Exception as e:
        print(f"[alert] option {type(e).__name__}", flush=True)
        parts.append("Option price not available right now. Use the Premium check in the Trade Log tab.")
    return "\n\n".join(parts)


def _record_once(state: dict) -> None:
    now = datetime.now(IST)
    if not _market_open_now(now):
        return
    snap = bridge.snapshot()
    price = (snap.get("ltp") or {}).get("NIFTY")
    if price and not snap.get("quoteError"):
        ts = time.time()
        p = float(price)
        # Stale-feed guard: an unchanged price for several minutes means the feed froze.
        if state.get("last_price") == p:
            state["same"] = state.get("same", 0) + 1
        else:
            state["same"], state["last_price"] = 0, p
        stale = state["same"] >= STALE_READINGS
        if not (RU.CONFIG["data"]["skip_stale_ticks"] and stale):   # frozen readings (holidays too) are not saved
            forecasts.add_tick(ts, p)
        minutes = now.hour * 60 + now.minute
        if stale:
            print("[guard] feed looks frozen; no new predictions this minute", flush=True)
        # Automatic signal log: uses the server's own ORB levels, places no orders.
        orb = bridge.orb("NIFTY")
        try:   # SENSEX data layer: its own table, never touches NIFTY rules or signals
            if not stale:
                sensex_store.add(ts, (snap.get("ltp") or {}).get("SENSEX"))
                sx_now = float((snap.get("ltp") or {}).get("SENSEX") or 0)
                so = _sensex_orb()
                if sx_now > 0 and so:
                    sx_pairs = SX.sensex_pairs(sensex_store, ts, now.strftime("%Y-%m-%d"))
                    sx_reg = SX.sensex_regime(sx_pairs, so["high"], so["low"])
                    sx_want = "IMBALANCED_UP" if DK.direction_for(sx_now, so["high"], so["low"])[0] == "CALL" else "IMBALANCED_DOWN"
                    sensex_alerter.check_new(ts, sx_now, so["high"], so["low"], minutes,
                                             gate=lambda d: (sx_reg["regime"] == ("IMBALANCED_UP" if d == "CALL" else "IMBALANCED_DOWN"), sx_reg["regime"]))
        except Exception as e:
            print(f"[sensex] {type(e).__name__}", flush=True)
        _latest.update({"ts": ts, "price": p, "stale": stale, "sx": (snap.get("ltp") or {}).get("SENSEX"),
                        "orb": {"high": float(orb["high"]), "low": float(orb["low"])} if orb.get("status") == "ok" else None})
        if orb.get("status") == "ok" and not stale:
            sid = signal_log.step(state, ts, p, orb["high"], orb["low"], minutes)
            if sid:
                try:   # tagging must never stop the recorder; a failure only leaves the row untagged
                    _tag_signal(sid, ts, p, now, orb, snap)
                except Exception as e:
                    print(f"[tag] {type(e).__name__}", flush=True)
            try:   # an alert problem must never stop the recorder
                alerter.check(now.strftime("%Y-%m-%d"), ts, p, orb["high"], orb["low"], minutes,
                              enrich=lambda d: _alert_extra(d, p, ts),
                              gate=lambda d: _alert_gate(d, p, ts, now, orb))
            except Exception as e:
                print(f"[alert] {type(e).__name__}", flush=True)
            try:   # channel B: new clear setups, separate chat, no time gap or daily cap
                alerterB.check_new(ts, p, orb["high"], orb["low"], minutes,
                                   enrich=lambda d: _alert_extra(d, p, ts),
                                   gate=lambda d: _alert_gate(d, p, ts, now, orb))
            except Exception as e:
                print(f"[alertB] {type(e).__name__}", flush=True)
        if not stale and now.minute % 5 == 0 and state.get("slot") != minutes:
            # Only horizons that finish before the close.
            allowed = [h for h in HORIZONS if minutes + h <= CLOSE_MIN]
            if allowed:
                recent = [x for _, x in forecasts.ticks_between(ts - 3600, ts)]
                window = [x for _, x in forecasts.ticks_between(ts - 900, ts)]
                direction = direction_from_prices(window)
                for h in allowed:
                    fid = forecasts.add_forecast(ts, h, make_band(p, recent, h), direction)
                    shadow.stamp_forecast(fid)
            state["slot"] = minutes
    forecasts.resolve_due(time.time())
    signal_log.resolve_due(time.time())
    try:
        _resolve_quotes(time.time())
    except Exception as e:
        print(f"[snapshot] {type(e).__name__}", flush=True)


def _recorder_loop() -> None:
    state: dict = {}
    while True:
        try:
            _record_once(state)
        except Exception as e:  # keep running; log only the error type
            print(f"[forecast] {type(e).__name__}", flush=True)
        time.sleep(60)


@app.on_event("startup")
def startup() -> None:
    guard.init_schema()
    vault.init()
    journal.init()
    forecasts.init()
    signal_log.init()
    shadow.init()
    sensex_store.init()
    candle_store.init()
    review_budget.init()
    threading.Thread(target=_recorder_loop, daemon=True).start()
    threading.Thread(target=_master_loop, daemon=True).start()


def _bearer(authorization: Optional[str]) -> Optional[str]:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


def require_key(
    x_api_key: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> None:
    """Accepts EITHER the server API key (X-API-Key, for tests/tools) OR a
    logged-in session token (Authorization: Bearer ...) from the website."""
    if API_KEY and x_api_key and hmac.compare_digest(x_api_key, API_KEY):
        return
    if sessions.is_valid(_bearer(authorization)):
        return
    raise HTTPException(status_code=401, detail="unauthorised")


class OpenTradeReq(BaseModel):
    symbol: str = Field(default="NIFTY", max_length=20)
    direction: str = Field(max_length=4)
    entry_price: float = Field(gt=0)
    stop_price: float = Field(gt=0)
    target_price: float = Field(gt=0)
    qty: int = Field(gt=0)
    lot_size: int = Field(gt=0)
    note: str = Field(default="", max_length=500)


class CloseTradeReq(BaseModel):
    exit_price: float = Field(ge=0)
    reason: str = Field(default="MANUAL", max_length=50)


class JournalPush(BaseModel):
    records: List[dict] = Field(default_factory=list, max_length=200)


class LoginReq(BaseModel):
    passkey: str = Field(min_length=1, max_length=200)


class KillSwitchReq(BaseModel):
    engaged: bool


class AskReq(BaseModel):
    question: str = Field(min_length=1, max_length=600)
    signal: Optional[str] = Field(default=None, max_length=10)
    session: Optional[str] = Field(default=None, max_length=20)


@app.get("/health")
def health():
    return {"status": "ok", "time_ist": datetime.now(IST).isoformat(timespec="seconds")}


@app.post("/api/login")
def login(b: LoginReq, request: Request):
    # Railway puts the real client IP in X-Forwarded-For; use it for the attempt limit.
    fwd = request.headers.get("x-forwarded-for", "")
    ip = fwd.split(",")[0].strip() or (request.client.host if request.client else "unknown")
    ok, msg, token = sessions.login(ip, b.passkey)
    if not ok:
        status = 429 if "Too many" in msg else 401
        raise HTTPException(status_code=status, detail=msg)
    return {"token": token, "expires_hours": SESSION_HOURS}


@app.post("/api/logout")
def logout(authorization: Optional[str] = Header(default=None)):
    sessions.logout(_bearer(authorization))
    return {"ok": True}


@app.get("/snapshot")
def snapshot():
    return bridge.snapshot()


@app.get("/api/risk/status", dependencies=[Depends(require_key)])
def risk_status():
    return guard.status()


@app.post("/api/trades/open", dependencies=[Depends(require_key)])
def open_trade(b: OpenTradeReq):
    ok, why, tid = guard.try_open_trade(b.symbol, b.direction, b.entry_price, b.stop_price,
                                        b.target_price, b.qty, b.lot_size, b.note)
    if not ok:
        raise HTTPException(status_code=409, detail=why)
    return {"id": tid}


@app.post("/api/trades/{trade_id}/close", dependencies=[Depends(require_key)])
def close_trade(trade_id: int, b: CloseTradeReq):
    res = guard.close_trade(trade_id, b.exit_price, b.reason)
    if res is None:
        raise HTTPException(status_code=404, detail="not an open trade")
    return res


@app.post("/api/risk/kill-switch", dependencies=[Depends(require_key)])
def kill_switch(b: KillSwitchReq):
    guard.set_kill_switch(b.engaged, who="api")
    return guard.status()


@app.get("/api/journal", dependencies=[Depends(require_key)])
def journal_get():
    return {"records": journal.list_recent()}


@app.post("/api/journal", dependencies=[Depends(require_key)])
def journal_post(b: JournalPush):
    return {"saved": journal.upsert(b.records)}


@app.get("/api/forecast", dependencies=[Depends(require_key)])
def forecast_view():
    open_rows = forecasts.open_forecasts()
    scored = _clean_scored(300)

    def direction_yes(r):
        if r["status"] != "scored" or r["actual"] is None:
            return None
        return bool(r["actual"] > r["base"]) if r["direction"] == "CALL" else bool(r["actual"] < r["base"])

    dir_summary = {}
    for h in HORIZONS:
        rows = [r for r in scored if r["horizon"] == h and direction_yes(r) is not None]
        yes = sum(1 for r in rows if direction_yes(r))
        rate = round(yes / len(rows), 3) if rows else None
        dir_summary[str(h)] = {"n": len(rows), "yes": yes, "rate": rate,
                               "vs_coin_flip": round(rate - 0.5, 3) if rate is not None else None,
                               "baseline": 0.5}
    return {
        "open": [{"horizon": r["horizon"], "direction": r["direction"], "base": r["base"], "lo": r["lo"],
                  "hi": r["hi"], "width": r["width"], "made_at": r["made_at"], "expires_at": r["expires_at"]}
                 for r in open_rows],
        "summary": {str(k): v for k, v in summarize_forecasts(scored).items()},
        "direction_summary": dir_summary,
        "recent": [{"made_at": r["made_at"], "expires_at": r["expires_at"], "horizon": r["horizon"],
                    "direction": r["direction"], "base": r["base"], "lo": r["lo"], "hi": r["hi"],
                    "actual": r["actual"], "status": r["status"],
                    "range_yes": (bool(r["inside"]) if r["status"] == "scored" else None),
                    "direction_yes": direction_yes(r)} for r in scored[:300]],
        "server_time": time.time(),
    }


@app.get("/api/signals", dependencies=[Depends(require_key)])
def signals_view():
    summary = signal_log.summary()
    return {
        "summary": {str(k): v for k, v in summary.items()},
        "recent": [{"made_at": r["made_at"], "direction": r["direction"], "entry": r["entry"],
                    "orb_high": r["orb_high"], "orb_low": r["orb_low"], "status": r["status"],
                    "m5": r["m5"], "m10": r["m10"], "m15": r["m15"], "m30": r["m30"],
                    "mfe30": r["mfe30"], "mae30": r["mae30"]} for r in signal_log.recent(40)],
    }


@app.get("/api/chart", dependencies=[Depends(require_key)])
def chart_view():
    """Latest session's saved prices plus the forecasts made that day, each marked right/wrong/open."""
    return CD.chart(forecasts, time.time(), VALID_FROM_TS)


@app.get("/api/stretch", dependencies=[Depends(require_key)])
def stretch_view():
    """How far price is from the previous close in daily sigmas, plus what past days showed."""
    return CD.stretch_report(forecasts, time.time())


@app.get("/api/feed", dependencies=[Depends(require_key)])
def feed_view():
    """Health of the price feed, for the status light in the header."""
    return CD.feed_status(forecasts, time.time(), _market_open_now(datetime.now(IST)))


@app.get("/api/alerts/status", dependencies=[Depends(require_key)])
def alerts_status():
    return alerter.status(datetime.now(IST).strftime("%Y-%m-%d"))


@app.post("/api/alerts/test", dependencies=[Depends(require_key)])
def alerts_test():
    return alerter.test(time.time(), datetime.now(IST).strftime("%Y-%m-%d"))


@app.get("/api/idea", dependencies=[Depends(require_key)])
def idea_view(side: str = "CALL", points: str = "10,16,26"):
    """Market context plus what saved history says about waiting for a pullback of each size (in NIFTY points)."""
    side = side.upper()
    if side not in ("CALL", "PUT"):
        raise HTTPException(status_code=400, detail="side must be CALL or PUT")
    try:
        pts = [min(300.0, max(1.0, float(x))) for x in points.split(",") if x.strip()][:5]
    except ValueError:
        raise HTTPException(status_code=400, detail="points must be numbers")
    return IDEA.build(forecasts, time.time(), side, pts)


@app.get("/api/shadow", dependencies=[Depends(require_key)])
def shadow_view():
    """Passed versus blocked setups for the current rule version, with real option results once they exist."""
    return shadow.summary()


@app.get("/api/desk", dependencies=[Depends(require_key)])
def desk_view():
    """Trade Desk home: the tick checklist and the verdict, with the option plan when the rules are met."""
    return _build_desk()


_CLOSED_ONLY = "The market is open. Run this after 3:40 PM IST or before 9:00 AM IST on a trading day."


@app.post("/api/backfill/probe", dependencies=[Depends(require_key)])
def backfill_probe():
    """Asks the broker for 1, 7, 15 and 30 days of 1-minute candles and reports what comes back. Saves nothing."""
    if _market_open_now(datetime.now(IST)):
        raise HTTPException(status_code=409, detail=_CLOSED_ONLY)
    return CS.probe(_candle_api)


@app.post("/api/backfill/start", dependencies=[Depends(require_key)])
def backfill_start(days: int = 60):
    """Fills the candle history table in the background (newest week first). Stops by itself if the market opens."""
    if _market_open_now(datetime.now(IST)):
        raise HTTPException(status_code=409, detail=_CLOSED_ONLY)
    started = backfiller.start(min(max(days, 7), 1000))
    return {"started": started, **backfiller.status()}


@app.get("/api/backfill/status", dependencies=[Depends(require_key)])
def backfill_status():
    return backfiller.status()


@app.get("/api/backtest", dependencies=[Depends(require_key)])
def backtest_view(unlock_holdout: int = 0):
    """Regime gate on saved history, split into discovery, validation and a sealed holdout."""
    return BT.build(candle_store, bool(unlock_holdout))


@app.get("/api/alerts/b/status", dependencies=[Depends(require_key)])
def alerts_b_status():
    return alerterB.status_b()


@app.get("/api/sensex/day", dependencies=[Depends(require_key)])
def sensex_day(day: str = ""):
    """SENSEX readings saved for one day (default today): count, first and last time, range, minutes missing."""
    d = day or datetime.now(IST).strftime("%Y-%m-%d")
    return sensex_store.day_summary(d)


def pairs_ts_last(ts: float) -> float:
    rows = sensex_store.ticks_between(ts - 300, ts)
    return rows[-1][0] if rows else 0.0


@app.get("/api/sensex/desk", dependencies=[Depends(require_key)])
def sensex_desk():
    """SENSEX checklist: the same required and supporting checks as NIFTY, without option quotes for now."""
    now = datetime.now(IST)
    ts = time.time()
    so = _sensex_orb()
    pairs = SX.sensex_pairs(sensex_store, ts, now.strftime("%Y-%m-%d"))
    price = pairs[-1][1] if pairs else None
    hi, lo = (so["high"], so["low"]) if so else (None, None)
    ctx = {"market_open": _market_open_now(now), "minutes": now.hour * 60 + now.minute, "today": now.strftime("%Y-%m-%d"),
           "price": price, "orb": {"high": hi, "low": lo} if hi else None, "feed_ok": bool(pairs) and (ts - pairs_ts_last(ts)) < 180,
           "pairs": pairs, "quote": None}
    out = DK.build(ctx)
    out["instrument"] = "SENSEX"
    out["note"] = "Option strike, premium, stop and target for SENSEX come in phase three."
    return out


@app.get("/api/orb", dependencies=[Depends(require_key)])
def orb_levels(symbol: str = "NIFTY"):
    if symbol not in ("NIFTY", "BANKNIFTY", "SENSEX"):
        raise HTTPException(status_code=400, detail="unknown symbol")
    return bridge.orb(symbol)


@app.get("/api/trades/open", dependencies=[Depends(require_key)])
def trades_open():
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(guard.db_path, timeout=30)) as c:
        c.row_factory = sqlite3.Row
        rows = c.execute("SELECT id, symbol, direction, entry_price, stop_price, target_price, qty, lot_size, "
                         "risk_amount, opened_at FROM desk_trades WHERE status='OPEN' ORDER BY id DESC").fetchall()
    return {"open": [dict(r) for r in rows]}


def _clean_scored(limit: int = 300):
    return [r for r in forecasts.recent_scored(limit=limit) if r["made_at"] >= VALID_FROM_TS]


def _report_rows(days: int):
    days = min(max(days, 1), 90)
    return R.build_rows([r for r in forecasts.recent_scored(limit=5000) if r["made_at"] >= VALID_FROM_TS],
                        days, time.time())


@app.get("/api/report/csv", dependencies=[Depends(require_key)])
def report_csv(days: int = 30):
    rows = _report_rows(days)
    stamp = datetime.now(IST).strftime("%Y%m%d")
    return Response(content=R.to_csv(rows), media_type="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=novaforge_report_{days}d_{stamp}.csv"})


@app.get("/api/report/analysis", dependencies=[Depends(require_key)])
def report_analysis(days: int = 30):
    return R.analyse(_report_rows(days))


@app.get("/api/report/reliability", dependencies=[Depends(require_key)])
def report_reliability(days: int = 30):
    """How much to trust the hit rates: ranges, lazy-rule baselines, break-even, window buckets."""
    return R.reliability(_report_rows(days))


@app.post("/api/report/review", dependencies=[Depends(require_key)])
def report_review(days: int = 30):
    month = datetime.now(IST).strftime("%Y-%m")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise HTTPException(status_code=503, detail="AI review is not set up on the server")
    if not review_budget.try_use(month):
        raise HTTPException(status_code=429, detail=f"Monthly AI review limit reached ({R.AI_MONTHLY_LIMIT})")
    summary = R.analyse(_report_rows(days))
    try:
        import anthropic
        client = anthropic.Anthropic()
        return {"review": R.ai_review(summary, client), "summary": summary}
    except Exception as e:
        print(f"[ai-review] {type(e).__name__}", flush=True)
        raise HTTPException(status_code=502, detail="AI review failed right now")


_master_cache = {"at": 0.0, "rows": []}


def _load_master_once() -> None:
    """Downloads Angel's instrument list (about 40 MB). Can be slow, so it runs in the background."""
    import json
    import urllib.request
    with urllib.request.urlopen(OL.SCRIP_MASTER_URL, timeout=180) as resp:
        rows = json.loads(resp.read().decode())
    if rows:
        _master_cache["rows"] = rows
        _master_cache["at"] = time.time()


def _master_loop() -> None:
    while True:
        try:
            if not _master_cache["rows"] or time.time() - _master_cache["at"] > 12 * 3600:
                _load_master_once()
                print("[master] instrument list loaded", flush=True)
        except Exception as e:
            print(f"[master] {type(e).__name__}", flush=True)
        time.sleep(600)


@app.get("/api/premium", dependencies=[Depends(require_key)])
def premium(strike: float, side: str = "PUT"):
    side = side.upper()
    if side not in ("CALL", "PUT"):
        raise HTTPException(status_code=400, detail="side must be CALL or PUT")
    if not (1000 <= strike <= 100000):
        raise HTTPException(status_code=400, detail="strike looks wrong")
    if not _master_cache["rows"]:
        raise HTTPException(status_code=503, detail="Instrument list is loading. Try again in a minute.")
    try:
        with bridge._lock:
            bridge._ensure_session()
            api = bridge._api
        return OL.get_option_quote(api, _master_cache["rows"], strike, side, datetime.now(IST).date())
    except Exception as e:
        print(f"[premium] {type(e).__name__}", flush=True)
        raise HTTPException(status_code=502, detail="Premium not available right now")


@app.get("/api/edge", dependencies=[Depends(require_key)])
def edge_report():
    return summarize(guard.closed_net_pnls())


@app.post("/api/ask", dependencies=[Depends(require_key)])
def ask_mantri(b: AskReq):
    today = datetime.now(IST).strftime("%Y-%m-%d")
    state = {k: v for k, v in {"signal": b.signal, "session": b.session}.items() if v}
    try:
        return {"answer": ask.ask(vault, "NIFTY", today, b.question, state or None)}
    except Exception:
        # Never leak internals or keys to the browser.
        raise HTTPException(status_code=502, detail="AI service unavailable right now")
