"""Indian F&O *options* friction model (long option buying, premium based).

IMPORTANT: every rate below is a parameter. STT on option sales is 0.15% of
premium since 1 Apr 2026. Brokerage, exchange charge and slippage depend on YOUR
broker / contract note - compare one real trade against this model and tune.
All prices are OPTION PREMIUMS (not index levels).
"""
from __future__ import annotations

import math
from typing import Dict

DEFAULTS = dict(
    brokerage_per_order=20.0,   # flat per executed order (broker specific)
    stt_rate=0.0015,            # on SELL premium
    exch_rate=0.00035,          # on total premium turnover (verify on contract note)
    sebi_rate=0.000001,         # Rs 10 per crore
    stamp_rate=0.00003,         # on BUY premium
    gst_rate=0.18,              # on brokerage + exchange + SEBI
    slippage_per_unit=0.50,     # premium points lost per side (spread/impact)
)


def _check(name: str, v: float, allow_zero: bool = False) -> None:
    if not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ValueError(f"{name} must be a finite number, got {v!r}")
    if v < 0 or (v == 0 and not allow_zero):
        raise ValueError(f"{name} must be {'>= 0' if allow_zero else '> 0'}, got {v!r}")


def validate_qty(qty: int, lot_size: int) -> None:
    """qty must be a positive whole multiple of the exchange lot size.
    Read lot_size from Angel's instrument master (field `lotsize`) - never hard-code."""
    if not isinstance(qty, int) or not isinstance(lot_size, int) or qty <= 0 or lot_size <= 0:
        raise ValueError("qty and lot_size must be positive integers")
    if qty % lot_size != 0:
        raise ValueError(f"qty {qty} is not a multiple of lot size {lot_size}")


def option_costs(buy_px: float, sell_px: float, qty: int, **overrides: float) -> float:
    p = {**DEFAULTS, **overrides}
    _check("buy_px", buy_px)
    _check("sell_px", sell_px, allow_zero=True)   # option can expire worthless
    if not isinstance(qty, int) or qty <= 0:
        raise ValueError("qty must be a positive integer")
    buy_v, sell_v = buy_px * qty, sell_px * qty
    turnover = buy_v + sell_v
    brok = 2 * p["brokerage_per_order"]
    stt = sell_v * p["stt_rate"]
    exch = turnover * p["exch_rate"]
    sebi = turnover * p["sebi_rate"]
    gst = (brok + exch + sebi) * p["gst_rate"]
    stamp = buy_v * p["stamp_rate"]
    slip = 2 * p["slippage_per_unit"] * qty
    return round(brok + stt + exch + sebi + gst + stamp + slip, 2)


def net_option_pnl(entry_premium: float, exit_premium: float, qty: int, **overrides: float) -> Dict[str, float]:
    """Long option (buy CE/PE, later sell). Both CALL and PUT trades are long options."""
    gross = (exit_premium - entry_premium) * qty
    costs = option_costs(entry_premium, exit_premium, qty, **overrides)
    return {"gross_pnl": round(gross, 2), "costs": costs, "net_pnl": round(gross - costs, 2)}


def breakeven_exit(entry_premium: float, qty: int, **overrides: float) -> float:
    """Exit premium at which net P&L = 0 (what the premium must rise to just to cover costs)."""
    p = entry_premium
    for _ in range(50):
        p_new = entry_premium + option_costs(entry_premium, p, qty, **overrides) / qty
        if abs(p_new - p) < 1e-9:
            break
        p = p_new
    return round(p, 4)
