"""NOVAFORGE backend (Railway).

Health check, live index prices (/snapshot via Angel SmartAPI), automatic ORB, risk guard,
edge report, vault, AI helper and shared journal. Protected routes accept the API key or a session token.
"""
import hmac
import os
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


@app.on_event("startup")
def startup() -> None:
    guard.init_schema()
    vault.init()
    journal.init()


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


@app.get("/api/orb", dependencies=[Depends(require_key)])
def orb_levels(symbol: str = "NIFTY"):
    if symbol not in ("NIFTY", "BANKNIFTY", "SENSEX"):
        raise HTTPException(status_code=400, detail="unknown symbol")
    return bridge.orb(symbol)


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
