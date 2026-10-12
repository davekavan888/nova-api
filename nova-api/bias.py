"""Directional confluence overlay + shadow logging.

SHADOW MODE FIRST: log scores for weeks, validate against outcomes, only then let the
overlay change live bias. Derivative inputs are optional; momentum-only still works.

Known limitation (by design, documented): a rise in OI is NOT proof of option WRITING.
Put OI up with put premium up is usually buying (bearish). Treat the OI term as a weak,
unvalidated hint until you add premium-change context and test it.
"""
from __future__ import annotations

import math
import os
import sqlite3
from contextlib import closing
from typing import Optional, Tuple


def _ok(x: Optional[float]) -> bool:
    return x is not None and isinstance(x, (int, float)) and math.isfinite(x)


def calculate_confluence_bias(
    momentum_score: float,
    pcr: Optional[float] = None,
    delta_call_oi: Optional[float] = None,
    delta_put_oi: Optional[float] = None,
    is_expiry_day: bool = False,
    mom_std: float = 1.5,
    oi_threshold: float = 500_000,
) -> Tuple[float, str]:
    """Returns (score in [-3, 3], notes). Raises ValueError on a non-finite momentum score."""
    if not _ok(momentum_score):
        raise ValueError("momentum_score must be a finite number")
    notes = []
    base = math.tanh(momentum_score / max(mom_std, 0.5)) * 1.8
    notes.append(f"mom {base:+.2f}")

    deriv = 0.0
    if pcr is not None and not _ok(pcr):
        notes.append("PCR invalid-ignored")
    elif pcr is not None and pcr > 0:
        if pcr > 1.35:
            deriv -= 0.40; notes.append(f"PCR high {pcr:.2f}")
        elif pcr < 0.70:
            deriv += 0.40; notes.append(f"PCR low {pcr:.2f}")
        elif pcr >= 1.05:
            deriv += 0.22; notes.append(f"PCR+ {pcr:.2f}")
        elif pcr <= 0.90:
            deriv -= 0.22; notes.append(f"PCR- {pcr:.2f}")

    if delta_call_oi is not None or delta_put_oi is not None:
        if _ok(delta_call_oi) and _ok(delta_put_oi):
            net = delta_put_oi - delta_call_oi
            if net > oi_threshold:
                deriv += 0.50; notes.append("PE OI up (support?)")
            elif net < -oi_threshold:
                deriv -= 0.50; notes.append("CE OI up (resistance?)")
        else:
            notes.append("OI invalid-ignored")

    if is_expiry_day:
        deriv *= 0.55
        notes.append("expiry-damped")

    total = max(-3.0, min(3.0, base + deriv))
    return round(total, 3), " | ".join(notes)


def init_shadow(db_path: str) -> None:
    d = os.path.dirname(db_path)
    if d:
        os.makedirs(d, exist_ok=True)
    with closing(sqlite3.connect(db_path, timeout=30)) as c:
        c.execute("PRAGMA journal_mode=WAL;")
        c.execute("""CREATE TABLE IF NOT EXISTS shadow_scores (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, symbol TEXT NOT NULL,
            spot REAL NOT NULL, momentum REAL, pcr REAL, d_call_oi REAL, d_put_oi REAL,
            is_expiry INTEGER, score_momentum_only REAL, score_confluence REAL, note TEXT)""")
        c.commit()


def log_shadow(db_path: str, ts_iso: str, symbol: str, spot: float, momentum: float,
               pcr: Optional[float] = None, d_call_oi: Optional[float] = None,
               d_put_oi: Optional[float] = None, is_expiry: bool = False) -> Tuple[float, float]:
    """Compute BOTH scores and store them with the spot price so outcomes can be
    joined later (spot at +5/+10/+30 min). Returns (momentum_only, confluence)."""
    only, _ = calculate_confluence_bias(momentum)
    conf, note = calculate_confluence_bias(momentum, pcr, d_call_oi, d_put_oi, is_expiry)
    with closing(sqlite3.connect(db_path, timeout=30)) as c:
        c.execute("INSERT INTO shadow_scores (ts,symbol,spot,momentum,pcr,d_call_oi,d_put_oi,is_expiry,"
                  "score_momentum_only,score_confluence,note) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (ts_iso, symbol, spot, momentum, pcr, d_call_oi, d_put_oi, int(is_expiry), only, conf, note))
        c.commit()
    return only, conf
