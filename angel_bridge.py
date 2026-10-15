"""Angel One SmartAPI bridge: login (with TOTP), live index prices and automatic ORB.

Secrets come ONLY from Railway variables:
  ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_PIN, ANGEL_TOTP_SECRET
Nothing here logs or returns those values. Errors are generic.

Data only: this module never places orders.
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone, time as dtime
from typing import Any, Callable, Dict, Optional

IST = timezone(timedelta(hours=5, minutes=30))

# (exchange, tradingsymbol, symboltoken). Verify tokens against Angel's scrip master
# (OpenAPIScripMaster.json) if a symbol returns no data.
INDEX = {
    "NIFTY": ("NSE", "Nifty 50", "99926000"),
    "BANKNIFTY": ("NSE", "Nifty Bank", "99926009"),
    "SENSEX": ("BSE", "SENSEX", "99919000"),
}
CACHE_SECONDS = 1.5
ORB_READY = dtime(9, 31)   # the 09:29 candle closes at 09:30; wait one minute for Angel to publish it


class AngelBridge:
    def __init__(self, clock: Optional[Callable[[], datetime]] = None) -> None:
        self._clock = clock or (lambda: datetime.now(IST))
        self._lock = threading.Lock()
        self._api: Any = None
        self._session_day: Optional[str] = None
        self._cache: Dict[str, Any] = {}
        self._cache_at = 0.0
        self._orb_cache: Dict[str, Dict[str, Any]] = {}

    def _login(self) -> None:
        from SmartApi import SmartConnect   # pip: smartapi-python
        import pyotp                        # pip: pyotp

        api = SmartConnect(api_key=os.environ["ANGEL_API_KEY"])
        code = pyotp.TOTP(os.environ["ANGEL_TOTP_SECRET"]).now()
        resp = api.generateSession(os.environ["ANGEL_CLIENT_CODE"], os.environ["ANGEL_PIN"], code)
        if not resp or not resp.get("status"):
            msg = (resp or {}).get("message", "no response")
            raise RuntimeError(f"Angel login failed: {msg}")
        self._api = api
        self._session_day = self._clock().strftime("%Y-%m-%d")

    def _ensure_session(self) -> None:
        today = self._clock().strftime("%Y-%m-%d")
        if self._api is None or self._session_day != today:
            self._login()

    def _ltp(self, name: str) -> float:
        exch, sym, tok = INDEX[name]
        resp = self._api.ltpData(exch, sym, tok)
        if not resp or not resp.get("status"):
            raise RuntimeError(f"no quote for {name}")
        return float(resp["data"]["ltp"])

    def snapshot(self) -> Dict[str, Any]:
        """Shape the website expects: {"ltp": {"NIFTY": ..., ...}, "time_ist": ..., "quoteError": ...}"""
        with self._lock:
            if self._cache and time.monotonic() - self._cache_at < CACHE_SECONDS:
                return self._cache
            prices: Dict[str, float] = {}
            error = ""
            try:
                self._ensure_session()
                for name in INDEX:
                    try:
                        prices[name] = self._ltp(name)
                    except Exception:
                        # one retry after a fresh login, in case the session expired
                        self._api = None
                        self._ensure_session()
                        prices[name] = self._ltp(name)
            except Exception as e:  # never echo secrets; report only the error type and safe text
                if str(e).startswith("Angel login failed") or str(e).startswith("no quote"):
                    error = str(e)
                elif isinstance(e, ModuleNotFoundError):
                    error = f"Missing Python module: {e.name}"
                else:
                    error = f"Angel data unavailable ({type(e).__name__})"
                print(f"[angel] {error}", flush=True)  # visible in Railway logs
                self._api = None
            out = {
                "ltp": prices,
                "time_ist": self._clock().isoformat(timespec="seconds"),
                "quoteError": error,
            }
            self._cache, self._cache_at = out, time.monotonic()
            return out

    def orb(self, name: str) -> Dict[str, Any]:
        """Opening range (09:15 to 09:30) high and low for today, read from Angel's 1-minute candles.

        status: ok | forming | closed | no_data | error. Only 'ok' is cached for the day.
        """
        if name not in INDEX:
            return {"status": "error", "detail": "unknown symbol"}
        now = self._clock()
        day = now.strftime("%Y-%m-%d")
        if now.weekday() >= 5:
            return {"status": "closed", "day": day}
        if now.time() < ORB_READY:
            return {"status": "forming", "day": day}
        key = f"{name}:{day}"
        with self._lock:
            if key in self._orb_cache:
                return self._orb_cache[key]
            try:
                self._ensure_session()
                exch, _sym, tok = INDEX[name]
                resp = self._api.getCandleData({
                    "exchange": exch,
                    "symboltoken": tok,
                    "interval": "ONE_MINUTE",
                    "fromdate": f"{day} 09:15",
                    "todate": f"{day} 09:31",
                }) or {}
            except Exception as e:
                print(f"[angel-orb] {type(e).__name__}", flush=True)
                return {"status": "error", "day": day,
                        "detail": f"Angel candle data unavailable ({type(e).__name__})"}
            rows = resp.get("data") if resp.get("status") else None
            if not rows:
                return {"status": "no_data", "day": day}
            opening = [r for r in rows
                       if len(r) >= 4 and "09:15" <= str(r[0])[11:16] < "09:30"]
            if not opening:
                return {"status": "no_data", "day": day}
            high = max(float(r[2]) for r in opening)
            low = min(float(r[3]) for r in opening)
            result = {"status": "ok", "day": day, "high": round(high, 2),
                      "low": round(low, 2), "candles": len(opening)}
            # keep only today's entries in the cache
            self._orb_cache = {k: v for k, v in self._orb_cache.items() if k.endswith(day)}
            self._orb_cache[key] = result
            return result
