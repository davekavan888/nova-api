"""
NOVAFORGE alerts + feed status. New file; uses only the standard library.

Telegram setup (do this privately, never paste the token in chat):
  Railway > nova-api > Variables:
    TELEGRAM_BOT_TOKEN = <token from @BotFather>
    TELEGRAM_CHAT_ID   = <your chat id>

Rules enforced here (all in SETTINGS):
- Silent unless 6 of 7 indicators agree, the market is not choppy and the feed is fresh.
- Only between 09:45 and 15:00 IST on weekdays, never inside an event mute window.
- 30-minute cooldown, at most 5 alerts a day, and an alert is valid for 10 minutes.
- One short "weakening" note if the view fades after an alert.
- paper_mode=True tags every message [PAPER]. Keep it True until the Report Card
  has reviewed 30 clean trading days, as per your own decision.
Counters are saved under DATA_DIR so a Railway restart does not reset them.
"""
import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

SETTINGS = {
    "paper_mode": True,
    "min_agree": 6,
    "cooldown_min": 30,
    "max_alerts_per_day": 5,
    "valid_for_min": 10,
    "earliest": (9, 45),
    "latest": (15, 0),
    # Fill in RBI, Fed, inflation or results windows, for example:
    # {"date": "2026-12-05", "from": "09:45", "to": "11:30"}
    "mute_windows": [],
}


def _state_path():
    return os.path.join(os.getenv("DATA_DIR", "/data"), "alert_state.json")


def _load(today):
    try:
        with open(_state_path()) as f:
            st = json.load(f)
        if st.get("date") == today:
            return st
    except Exception:
        pass
    return {"date": today, "count": 0, "last_sent": None, "active": None}


def _save(st):
    try:
        os.makedirs(os.path.dirname(_state_path()), exist_ok=True)
        with open(_state_path(), "w") as f:
            json.dump(st, f)
    except Exception:
        pass


def send_telegram(text):
    """Returns (ok, info). Never logs the token."""
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return False, "Telegram is not configured (missing env variables)."
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        with urllib.request.urlopen(req, timeout=10) as r:
            return (r.status == 200), f"HTTP {r.status}"
    except Exception as e:
        return False, f"Telegram send failed: {type(e).__name__}"


def _in_window(now, s):
    if now.weekday() >= 5:
        return False
    return dtime(*s["earliest"]) <= now.time() <= dtime(*s["latest"])


def _muted(now, s):
    for w in s["mute_windows"]:
        if w.get("date") == now.strftime("%Y-%m-%d"):
            a = dtime(*map(int, w["from"].split(":")))
            b = dtime(*map(int, w["to"].split(":")))
            if a <= now.time() <= b:
                return True
    return False


def _message(res, s, now):
    tag = "[PAPER] " if s["paper_mode"] else ""
    want = 1 if res["lean"] == "CALL" else -1
    lines = [
        f"{tag}{res['lean']} pressure: {res['agree']} of {res['available']} indicators agree",
        f"NIFTY {res['price']:.1f} at {now.strftime('%H:%M')} IST",
    ]
    if res.get("cancel_level"):
        word = "below" if res["lean"] == "CALL" else "above"
        lines.append(f"This view is cancelled if price closes back {word} {res['cancel_level']:.1f}")
    why = [v["reason"] for v in res["votes"] if v["vote"] == want]
    lines.append("Why: " + " ".join(why))
    lines.append(f"Valid for about {s['valid_for_min']} minutes. Open the desk and check your plan "
                 "and limits first. This is not an order.")
    return "\n".join(lines)


def maybe_alert(result, feed_fresh=True, now=None, send=None, settings=None):
    """Call once a minute with the output of confluence.analyse()."""
    s = dict(SETTINGS)
    if settings:
        s.update(settings)
    now = now or datetime.now(IST)
    send = send or send_telegram
    st = _load(now.strftime("%Y-%m-%d"))

    act = st.get("active")
    if act and now - datetime.fromisoformat(act["sent_at"]) > timedelta(minutes=s["valid_for_min"]):
        st["active"] = act = None

    # Weakening note, once per alert
    if act and not act.get("weak_sent") and result["lean"] != act["lean"]:
        ok, info = send(f"{'[PAPER] ' if s['paper_mode'] else ''}Setup weakening: the earlier "
                        f"{act['lean']} view no longer has agreement ({result['lean']}). "
                        "Re-check the desk before acting.")
        if ok:
            act["weak_sent"] = True
            _save(st)
        return {"action": "weakening", "ok": ok, "info": info}

    why = None
    if not feed_fresh:
        why = "feed is not fresh"
    elif not _in_window(now, s):
        why = "outside the alert window"
    elif _muted(now, s):
        why = "event mute window"
    elif result["lean"] not in ("CALL", "PUT"):
        why = "no clear lean"
    elif result["chop"]:
        why = "market is choppy"
    elif result["agree"] < s["min_agree"]:
        why = f"only {result['agree']} votes agree, need {s['min_agree']}"
    elif st["count"] >= s["max_alerts_per_day"]:
        why = "daily alert cap reached"
    elif st["last_sent"] and now - datetime.fromisoformat(st["last_sent"]) < timedelta(minutes=s["cooldown_min"]):
        why = "cooldown"
    if why:
        return {"action": "none", "why": why}

    ok, info = send(_message(result, s, now))
    if ok:
        st["count"] += 1
        st["last_sent"] = now.isoformat()
        st["active"] = {"lean": result["lean"], "sent_at": now.isoformat(), "weak_sent": False}
        _save(st)
    return {"action": "sent" if ok else "send_failed", "ok": ok, "info": info}


def feed_status(last_tick_time, recent_prices, now=None):
    """LIVE / STALE / CLOSED for the feed-status light.
    last_tick_time: tz-aware datetime of the newest price. recent_prices: last few minute prices.
    NSE holidays are not handled; on a holiday this shows STALE during market hours."""
    now = now or datetime.now(IST)
    if now.weekday() >= 5 or not (dtime(9, 15) <= now.time() <= dtime(15, 30)):
        return {"status": "CLOSED", "reason": "Market is closed."}
    if last_tick_time is None:
        return {"status": "STALE", "reason": "No price received yet today."}
    age = (now - last_tick_time).total_seconds()
    if age > 120:
        return {"status": "STALE", "reason": f"No new price for {int(age)} seconds."}
    if len(recent_prices) >= 2 and recent_prices[-1] == recent_prices[-2]:
        return {"status": "STALE", "reason": "Price unchanged for 2 minute readings."}
    return {"status": "LIVE", "reason": f"Last price {int(age)} seconds ago."}
