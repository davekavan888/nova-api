"""Telegram alerts for CALL / PUT SETUP changes. It only sends a message; it never places orders.

Same rule as the Trade Desk status: price beyond the ORB level by BUFFER points on CONFIRM readings
in a row. An alert fires once per setup, then stays quiet until the setup changes. If the cooldown or daily cap
blocks it, it is sent as soon as allowed, provided the setup still holds. Limits: one alert per cooldown, a daily cap, and only between 9:31 and 15:00 IST.

Needs two Railway variables: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID. Without them nothing is sent.
The token is never printed or logged.
"""
from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

BUFFER = float(os.environ.get("NOVA_ALERT_BUFFER", "5"))
CONFIRM = 2
COOLDOWN_MIN = int(os.environ.get("NOVA_ALERT_COOLDOWN_MIN", "30"))
MAX_PER_DAY = int(os.environ.get("NOVA_ALERT_MAX_PER_DAY", "5"))
START_MIN, END_MIN = 9 * 60 + 31, 15 * 60
TEST_GAP_SEC = 10
IST = timezone(timedelta(hours=5, minutes=30))


class AlertBot:
    def __init__(self) -> None:
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        self.dir, self.count, self.alerted = "WAIT", 0, False
        self.last_sent, self.day, self.sent_today = 0.0, "", 0
        self.last_error = ""
        self.last_test = 0.0
        self.blocked_today, self.last_blocked, self.blocked_day = 0, "", ""

    def configured(self) -> bool:
        return bool(self.token and self.chat)

    def send(self, text: str) -> bool:
        if not self.configured():
            return False
        try:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                data=json.dumps({"chat_id": self.chat, "text": text}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=8) as r:
                ok = r.status == 200
            self.last_error = "" if ok else "Telegram refused the message"
            return ok
        except Exception as e:      # never include the URL: it holds the token
            self.last_error = f"{type(e).__name__} {getattr(e, 'code', '')}".strip()
            return False

    def check(self, day: str, ts: float, price: float, high: float, low: float, minutes: int,
              enrich: Optional[Callable[[str], str]] = None,
              gate: Optional[Callable[[str], Any]] = None) -> Optional[str]:
        """Feed one minute reading. Returns CALL or PUT if an alert was sent."""
        if not self.configured():
            return None
        if not (START_MIN <= minutes <= END_MIN):
            self.dir, self.count, self.alerted = "WAIT", 0, False
            return None
        raw = "CALL" if price > high + BUFFER else "PUT" if price < low - BUFFER else "WAIT"
        if raw == self.dir:
            self.count += 1
        else:
            self.dir, self.count, self.alerted = raw, 1, False
        if raw == "WAIT" or self.count < CONFIRM or self.alerted:
            return None
        if day != self.day:
            self.day, self.sent_today = day, 0
        if self.sent_today >= MAX_PER_DAY or ts - self.last_sent < COOLDOWN_MIN * 60:
            return None
        if gate is not None:      # regime and spread gates: an alert waits until they allow it, if the setup still holds
            try:
                allowed, why = gate(raw)
            except Exception as e:
                allowed, why = True, ""
                self.last_error = f"gate failed: {type(e).__name__}"
            if not allowed:
                if self.blocked_day != day:
                    self.blocked_day, self.blocked_today = day, 0
                if why != self.last_blocked:
                    self.blocked_today += 1
                self.last_blocked = why
                return None
        level = high if raw == "CALL" else low
        when = datetime.fromtimestamp(ts, IST).strftime("%I:%M %p").lstrip("0")
        head = (f"NOVAFORGE {raw} SETUP · {when}\n"
                f"NIFTY now {price:.1f}. It is {abs(price - level):.0f} pts {'above the ORB high' if raw == 'CALL' else 'below the ORB low'} "
                f"({level:.1f}) and held for {self.count} readings.")
        extra = ""
        if enrich is not None:
            try:      # the alert must go out even if the extra lines fail
                extra = enrich(raw) or ""
            except Exception as e:
                self.last_error = f"extra lines failed: {type(e).__name__}"
        text = (head + ("\n\n" + extra if extra else "") +
                "\n\nA setup is not an order. Ranges are estimates from recent moves, not forecasts. Not investment advice.")
        if self.send(text):
            self.last_sent, self.sent_today, self.alerted = ts, self.sent_today + 1, True
            return raw
        return None

    def status(self, day: str) -> Dict[str, Any]:
        return {"configured": self.configured(), "sent_today": self.sent_today if self.day == day else 0,
                "max_per_day": MAX_PER_DAY, "cooldown_min": COOLDOWN_MIN,
                "last_sent": self.last_sent or None, "last_error": self.last_error,
                "blocked_today": self.blocked_today if self.blocked_day == day else 0, "last_blocked": self.last_blocked}

    def test(self, now: float, day: str) -> Dict[str, Any]:
        if not self.configured():
            return {**self.status(day), "ok": False, "message": "Not set up yet."}
        if now - self.last_test < TEST_GAP_SEC:
            return {**self.status(day), "ok": False, "message": "Wait a few seconds between tests."}
        self.last_test = now
        ok = self.send("NOVAFORGE test alert: Telegram is connected. Real alerts arrive only when a CALL or PUT SETUP forms.")
        return {**self.status(day), "ok": ok, "message": "Test sent. Check Telegram." if ok else "Could not send. See the error below."}
