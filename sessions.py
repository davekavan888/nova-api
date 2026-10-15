"""Passkey login on the server: checks NOVA_PASSKEY and issues a random session token.

- Passkey lives only in Railway (NOVA_PASSKEY), never in the website code.
- Wrong passkeys are counted per client IP; 5 failures lock that IP for 15 minutes.
- Tokens expire after NOVA_SESSION_HOURS (default 12). Tokens are kept in memory,
  so a Railway restart logs you out (safe default).
"""
from __future__ import annotations

import hmac
import os
import secrets
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

SESSION_HOURS = float(os.environ.get("NOVA_SESSION_HOURS", "12"))
MAX_FAILS = 5
LOCK_SECONDS = 15 * 60


class SessionStore:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._tokens: Dict[str, float] = {}
        self._fails: Dict[str, List[float]] = {}

    def login(self, ip: str, passkey: str) -> Tuple[bool, str, Optional[str]]:
        """Returns (ok, message, token). Message never reveals the real passkey."""
        now = self._clock()
        with self._lock:
            fails = [t for t in self._fails.get(ip, []) if now - t < LOCK_SECONDS]
            self._fails[ip] = fails
            if len(fails) >= MAX_FAILS:
                return False, "Too many attempts. Wait 15 minutes and try again.", None
            expected = os.environ.get("NOVA_PASSKEY", "")
            if not expected:
                return False, "Passkey is not configured on the server", None
            if not hmac.compare_digest(passkey.encode("utf-8"), expected.encode("utf-8")):
                fails.append(now)
                return False, "Incorrect passkey", None
            self._fails.pop(ip, None)
            token = secrets.token_urlsafe(32)
            self._tokens[token] = now + SESSION_HOURS * 3600
            self._prune(now)
            return True, "ok", token

    def is_valid(self, token: Optional[str]) -> bool:
        if not token:
            return False
        now = self._clock()
        with self._lock:
            exp = self._tokens.get(token)
            if exp is None:
                return False
            if now >= exp:
                self._tokens.pop(token, None)
                return False
            return True

    def logout(self, token: Optional[str]) -> None:
        if token:
            with self._lock:
                self._tokens.pop(token, None)

    def _prune(self, now: float) -> None:
        for t in [t for t, exp in self._tokens.items() if now >= exp]:
            self._tokens.pop(t, None)
