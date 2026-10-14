"""Angel One SmartAPI bridge: login (with TOTP) and live index prices.

Secrets come ONLY from Railway variables:
  ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_PIN, ANGEL_TOTP_SECRET
Nothing here logs or returns those values. Errors are generic.

Data only: this module never places orders.
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

IST = timezone(timedelta(hours=5, minutes=30))

# (exchange, tradingsymbol, symboltoken). Verify tokens against Angel's scrip master
# (OpenAPIScripMaster.json) if a symbol returns no data.
INDEX = {
    "NIFTY": ("NSE", "Nifty 50", "99926000"),
    "BANKNIFTY": ("NSE", "Nifty Bank", "99926009"),
    "SENSEX": ("BSE", "SENSEX", "99919000"),
}
CACHE_SECONDS = 1.5


class AngelBridge:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._api: Any = None
        self._session_day: str | None = None
        self._cache: Dict[str, Any] = {}
        self._cache_at = 0.0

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
        self._session_day = datetime.now(IST).strftime("%Y-%m-%d")

    def _ensure_session(self) -> None:
        today = datetime.now(IST).strftime("%Y-%m-%d")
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
                "time_ist": datetime.now(IST).isoformat(timespec="seconds"),
                "quoteError": error,
            }
            self._cache, self._cache_at = out, time.monotonic()
            return out
