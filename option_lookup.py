"""Exact option premium lookup: finds the contract for a strike and side, then reads its quote.

The buying price is the ASK (best sell offer), because that is what you pay to buy now.
LTP is the last traded price and can be older than the current offer.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional

SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"


def _strike_value(raw: Any) -> float:
    v = float(raw)
    # Angel stores strikes multiplied by 100 (for example 2250000 means 22500).
    return v / 100 if v >= 100000 else v


def _expiry_date(text: str) -> Optional[date]:
    try:
        return datetime.strptime(text.strip().upper(), "%d%b%Y").date()
    except ValueError:
        return None


def find_contract(master: List[Dict[str, Any]], strike: float, side: str, today: date) -> Optional[Dict[str, Any]]:
    """Nearest unexpired NIFTY option for the strike. side is CALL or PUT."""
    suffix = "CE" if side == "CALL" else "PE"
    best = None
    for row in master:
        if row.get("exch_seg") != "NFO" or row.get("name") != "NIFTY":
            continue
        sym = str(row.get("symbol", ""))
        if not sym.endswith(suffix) or row.get("instrumenttype") != "OPTIDX":
            continue
        if abs(_strike_value(row.get("strike", 0)) - strike) > 0.01:
            continue
        exp = _expiry_date(str(row.get("expiry", "")))
        if exp is None or exp < today:
            continue
        if best is None or exp < best["expiry_date"]:
            best = {"token": str(row["token"]), "tradingsymbol": row["symbol"], "expiry_date": exp,
                    "lot_size": int(float(row.get("lotsize", 0) or 0))}
    return best


def parse_quote(ltp_resp: Dict[str, Any], full_resp: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"ltp": None, "ask": None, "bid": None, "oi": None}
    if ltp_resp and ltp_resp.get("status") and ltp_resp.get("data"):
        out["ltp"] = float(ltp_resp["data"].get("ltp") or 0) or None
    fetched = ((full_resp or {}).get("data") or {}).get("fetched") or []
    if fetched:
        f = fetched[0]
        depth = f.get("depth") or {}
        sells = depth.get("sell") or []
        buys = depth.get("buy") or []
        if sells and float(sells[0].get("price") or 0) > 0:
            out["ask"] = float(sells[0]["price"])
        if buys and float(buys[0].get("price") or 0) > 0:
            out["bid"] = float(buys[0]["price"])
        if f.get("opnInterest") is not None:
            out["oi"""Exact option premium lookup: finds the contract for a strike and side, then reads its quote.

The buying price is the ASK (best sell offer), because that is what you pay to buy now.
LTP is the last traded price and can be older than the current offer.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional

SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"


def _strike_value(raw: Any) -> float:
    v = float(raw)
    # Angel stores strikes multiplied by 100 (for example 2250000 means 22500).
    return v / 100 if v >= 100000 else v


def _expiry_date(text: str) -> Optional[date]:
    try:
        return datetime.strptime(text.strip().upper(), "%d%b%Y").date()
    except ValueError:
        return None


def find_contract(master: List[Dict[str, Any]], strike: float, side: str, today: date) -> Optional[Dict[str, Any]]:
    """Nearest unexpired NIFTY option for the strike. side is CALL or PUT."""
    suffix = "CE" if side == "CALL" else "PE"
    best = None
    for row in master:
        if row.get("exch_seg") != "NFO" or row.get("name") != "NIFTY":
            continue
        sym = str(row.get("symbol", ""))
        if not sym.endswith(suffix) or row.get("instrumenttype") != "OPTIDX":
            continue
        if abs(_strike_value(row.get("strike", 0)) - strike) > 0.01:
            continue
        exp = _expiry_date(str(row.get("expiry", "")))
        if exp is None or exp < today:
            continue
        if best is None or exp < best["expiry_date"]:
            best = {"token": str(row["token"]), "tradingsymbol": row["symbol"], "expiry_date": exp,
                    "lot_size": int(float(row.get("lotsize", 0) or 0))}
    return best


def parse_quote(ltp_resp: Dict[str, Any], full_resp: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"ltp": None, "ask": None, "bid": None, "oi": None}
    if ltp_resp and ltp_resp.get("status") and ltp_resp.get("data"):
        out["ltp"] = float(ltp_resp["data"].get("ltp") or 0) or None
    fetched = ((full_resp or {}).get("data") or {}).get("fetched") or []
    if fetched:
        f = fetched[0]
        depth = f.get("depth") or {}
        sells = depth.get("sell") or []
        buys = depth.get("buy") or []
        if sells and float(sells[0].get("price") or 0) > 0:
            out["ask"] = float(sells[0]["price"])
        if buys and float(buys[0].get("price") or 0) > 0:
            out["bid"] = float(buys[0]["price"])
        if f.get("opnInterest") is not None:
            out["oi"] = int(f["opnInterest"])
    return out


def get_option_quote(api: Any, master: List[Dict[str, Any]], strike: float, side: str, today: date) -> Dict[str, Any]:
    contract = find_contract(master, strike, side, today)
    if contract is None:
        return {"status": "not_found", "detail": f"No NIFTY {side} contract found for {strike:g}"}
    ltp_resp = api.ltpData("NFO", contract["tradingsymbol"], contract["token"])
    full_resp = api.getMarketData("FULL", {"NFO": [contract["token"]]})
    q = parse_quote(ltp_resp, full_resp)
    return {
        "status": "ok",
        "tradingsymbol": contract["tradingsymbol"],
        "expiry": contract["expiry_date"].isoformat(),
        "lot_size": contract["lot_size"],
        "strike": strike,
        "side": side,
        **q,
        "note": "Pay about the ASK to buy now. Spread = ask minus bid; a wide spread means a costly fill.",
    }
"] = int(f["opnInterest"])
    return out


def get_option_quote(api: Any, master: List[Dict[str, Any]], strike: float, side: str, today: date) -> Dict[str, Any]:
    contract = find_contract(master, strike, side, today)
    if contract is None:
        return {"status": "not_found", "detail": f"No NIFTY {side} contract found for {strike:g}"}
    ltp_resp = api.ltpData("NFO", contract["tradingsymbol"], contract["token"])
    full_resp = api.getMarketData("FULL", {"NFO": [contract["token"]]})
    q = parse_quote(ltp_resp, full_resp)
    return {
        "status": "ok",
        "tradingsymbol": contract["tradingsymbol"],
        "expiry": contract["expiry_date"].isoformat(),
        "lot_size": contract["lot_size"],
        "strike": strike,
        "side": side,
        **q,
        "note": "Pay about the ASK to buy now. Spread = ask minus bid; a wide spread means a costly fill.",
    }
