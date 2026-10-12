"""Go / no-go evidence check on CLOSED trades' NET P&L (after costs).

Hit rate alone is not evidence. A 55% hit rate on 100 trades is statistically
indistinguishable from 50%. This module reports expectancy with a confidence
interval and refuses to say VALIDATED until the sample is big enough.
"""
from __future__ import annotations

import math
from typing import Dict, List, Sequence, Tuple


def wilson_interval(wins: int, n: int, z: float = 1.96) -> Tuple[float, float]:
    if n <= 0:
        return (0.0, 1.0)
    p = wins / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, centre - half), min(1.0, centre + half))


def summarize(net_pnls: Sequence[float]) -> Dict[str, object]:
    x: List[float] = [float(v) for v in net_pnls if v is not None and math.isfinite(v)]
    n = len(x)
    out: Dict[str, object] = {"n": n}
    if n == 0:
        out["verdict"] = "INSUFFICIENT_DATA - no closed trades yet; keep paper trading"
        return out
    wins = [v for v in x if v > 0]
    losses = [v for v in x if v <= 0]
    mean = sum(x) / n
    sd = math.sqrt(sum((v - mean) ** 2 for v in x) / (n - 1)) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n > 1 else float("inf")
    ci_lo = mean - 1.96 * se
    ci_hi = mean + 1.96 * se
    gw, gl = sum(wins), -sum(losses)
    pf = (gw / gl) if gl > 0 else (float("inf") if gw > 0 else 0.0)
    avg_w = gw / len(wins) if wins else 0.0
    avg_l = gl / len(losses) if losses else 0.0
    be_wr = (avg_l / (avg_w + avg_l)) if (avg_w + avg_l) > 0 else float("nan")
    peak = cum = mdd = 0.0
    for v in x:
        cum += v
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
    wlo, whi = wilson_interval(len(wins), n)
    out.update(
        win_rate=round(len(wins) / n, 4), win_rate_95ci=(round(wlo, 4), round(whi, 4)),
        expectancy_per_trade=round(mean, 2), expectancy_95ci=(round(ci_lo, 2), round(ci_hi, 2)),
        profit_factor=round(pf, 3) if math.isfinite(pf) else pf,
        avg_win=round(avg_w, 2), avg_loss=round(avg_l, 2),
        breakeven_win_rate=round(be_wr, 4) if math.isfinite(be_wr) else None,
        max_drawdown=round(mdd, 2), total_net_pnl=round(sum(x), 2),
    )
    if n < 100:
        out["verdict"] = "INSUFFICIENT_DATA - fewer than 100 closed trades; paper trading only"
    elif mean <= 0:
        out["verdict"] = "NO_EDGE - net expectancy not positive after costs; do NOT trade real money"
    elif n >= 200 and ci_lo > 0 and pf >= 1.2:
        out["verdict"] = "VALIDATED - positive after costs with 95% confidence; scale up slowly"
    else:
        out["verdict"] = "PROMISING_BUT_UNPROVEN - paper or 1-lot only until n>=200 and CI above zero"
    return out
