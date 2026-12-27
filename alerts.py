"""Channel B: alerts on every NEW clear setup, to a separate Telegram chat. No fixed time gap, no daily cap.

A setup fires only when all of these hold:
  - the same regime and spread gates as channel A allow it,
  - price has held beyond the opening-range trigger for CONFIRM readings,
  - the situation has changed since the last alert: the direction flipped, or price went back inside the
    opening range before the new move started.
A continuing move never sends repeats, so one swing is one alert. Paper signals only; never an order.
Uses the same bot and chat as channel A unless TELEGRAM_CHAT_ID_B is set to a second chat.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

from alerts import AlertBot, BUFFER, CONFIRM, START_MIN, END_MIN

IST = timezone(timedelta(hours=5, minutes=30))


class AlertBotB(AlertBot):
    def __init__(self) -> None:
        super().__init__()
        # Same chat as channel A unless TELEGRAM_CHAT_ID_B is set. The label tells the two apart.
        self.chat = os.environ.get("TELEGRAM_CHAT_ID_B", "").strip() or os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        self.last_dir: Optional[str] = None      # direction of the last alert sent
        self.inside_since_last = True            # True at start, and whenever price returns inside the range
        self.sent_b = 0
        self.last_b_ts = 0.0

    def check_new(self, ts: float, price: float, high: float, low: float, minutes: int,
                  enrich: Optional[Callable[[str], str]] = None,
                  gate: Optional[Callable[[str], Any]] = None) -> Optional[str]:
        if not self.configured():
            return None
        if not (START_MIN <= minutes <= END_MIN):
            self.dir, self.count = "WAIT", 0
            self.inside_since_last = True
            return None
        raw = "CALL" if price > high + BUFFER else "PUT" if price < low - BUFFER else "WAIT"
        if raw == "WAIT":
            self.inside_since_last = True        # back inside the range: the next breakout is a new setup
            self.dir, self.count = "WAIT", 0
            return None
        if raw == self.dir:
            self.count += 1
        else:
            self.dir, self.count = raw, 1
        if self.count != CONFIRM:
            return None
        changed = self.last_dir is None or raw != self.last_dir or self.inside_since_last
        if not changed:
            return None                          # same swing still running: no repeat
        if gate is not None:
            try:
                allowed, why = gate(raw)
            except Exception as e:
                allowed, why = False, f"gate failed {type(e).__name__}"
            if not allowed:
                return None
        level = high if raw == "CALL" else low
        when = datetime.fromtimestamp(ts, IST).strftime("%I:%M %p").lstrip("0")
        head = (f"B · NEW SETUP · {raw} · {when}\n"
                f"NIFTY now {price:.1f}. {abs(price - level):.0f} pts {'above the ORB high' if raw == 'CALL' else 'below the ORB low'} "
                f"({level:.1f}), held for {self.count} readings.")
        extra = ""
        if enrich is not None:
            try:
                extra = enrich(raw) or ""
            except Exception as e:
                self.last_error = f"extra lines failed: {type(e).__name__}"
        text = (head + ("\n\n" + extra if extra else "") +
                "\n\nPaper signal, not an order. Ranges are estimates, not forecasts. Not investment advice.")
        if self.send(text):
            self.last_dir, self.inside_since_last = raw, False
            self.sent_b += 1
            self.last_b_ts = ts
            return raw
        return None

    def status_b(self) -> Dict[str, Any]:
        return {"configured": self.configured(), "sent": self.sent_b, "last_direction": self.last_dir,
                "last_sent": self.last_b_ts or None, "last_error": self.last_error}
