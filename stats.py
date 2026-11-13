v"""stats.py - honest measurement helpers for the NOVAFORGE Report Card.

Pure Python, no dependencies. Nothing here predicts anything; it only tells you
how much to trust a hit rate, how it compares with lazy rules, and what it means
in rupees.

Direction rows use: pred in {"CALL", "PUT"}, actual in {"UP", "DOWN", None}.
Rows with actual None (flat / unresolved) are skipped.

Overlap: predictions are made every few minutes but look several minutes ahead,
so neighbouring rows share most of their outcome. Pass horizon_min and the ranges
are widened as if only the roughly independent (non-overlapping) windows counted.
Rows inside one trading day also tend to move together, so days matter more than rows.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Callable, Iterable, Sequence

Z95 = 1.96
MIN_ROWS_VERDICT = 30     # below this (effective) count, no verdict at all
MIN_ROWS_BUCKET = 100     # below this many raw rows, a bucket is hidden


def wilson_interval(hits: int, n: int, z: float = Z95) -> tuple[float, float]:
    """95% range for the true hit rate. Better than hits/n +- error for small n."""
    if n <= 0:
        return (0.0, 1.0)
    p = hits / n
    z2 = z * z
    denom = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / denom
    margin = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / denom
    return (max(0.0, centre - margin), min(1.0, centre + margin))


def effective_counts(hits: int, n: int, horizon_min: float | None = None,
                     step_min: float = 5) -> tuple[int, int]:
    """Scale counts down to roughly independent windows.

    A 30-minute prediction made every 5 minutes overlaps its neighbours, so only
    about one row in six is new information.
    """
    if not horizon_min or horizon_min <= step_min or n <= 0:
        return hits, n
    n_eff = max(1, round(n * step_min / horizon_min))
    return round(hits * n_eff / n), n_eff


def hit_rate_summary(hits: int, n: int, reference: float = 0.5,
                     reference_name: str = "a coin flip",
                     min_rows: int = MIN_ROWS_VERDICT,
                     horizon_min: float | None = None, step_min: float = 5) -> dict:
    """Hit rate + range + plain-English verdict against a reference rate."""
    h_eff, n_eff = effective_counts(hits, n, horizon_min, step_min)
    low, high = wilson_interval(h_eff, n_eff)
    rate = hits / n if n else 0.0
    if n_eff < min_rows:
        code = "too_few"
        text = f"Only {n_eff} independent windows ({n} rows) - too few to judge (need {min_rows}+)."
    elif low > reference:
        code = "above"
        text = f"Above {reference_name} at 95% confidence. Keep measuring on new days."
    elif high < reference:
        code = "below"
        text = f"Below {reference_name} at 95% confidence."
    else:
        code = "inconclusive"
        text = f"Not proven different from {reference_name}."
    return {"hits": hits, "n": n, "n_effective": n_eff, "rate": rate,
            "low": low, "high": high, "verdict": code, "text": text}


def baseline_comparison(rows: Sequence[tuple[str, str | None]],
                        horizon_min: float | None = None, step_min: float = 5) -> dict:
    """Compare a rule with lazy baselines on the same chronological rows.

    rows: [(pred, actual), ...] oldest first, one row per prediction slot.
    Baselines: always CALL, always PUT, repeat the last move that was already KNOWN.

    "Known" matters: a prediction made now looking `horizon_min` ahead cannot see the
    outcome of a prediction made one slot earlier, because that one has not finished yet.
    So repeat_last looks back horizon_min / step_min slots, not one slot. Looking back
    only one slot would use the future and flatter the baseline.
    """
    kw = {"horizon_min": horizon_min, "step_min": step_min}
    resolved = [(p, a) for p, a in rows if a in ("UP", "DOWN") and p in ("CALL", "PUT")]
    n = len(resolved)
    rule_hits = sum(1 for p, a in resolved if (p == "CALL") == (a == "UP"))
    up = sum(1 for _, a in resolved if a == "UP")

    lag = max(1, round(horizon_min / step_min)) if horizon_min else 1
    rep_n = rep_hits = 0
    for i in range(lag, len(rows)):
        a, b = rows[i][1], rows[i - lag][1]
        if a in ("UP", "DOWN") and b in ("UP", "DOWN"):
            rep_n += 1
            rep_hits += 1 if a == b else 0

    out = {
        "rule": hit_rate_summary(rule_hits, n, **kw),
        "always_call": hit_rate_summary(up, n, reference_name="the rule", **kw),
        "always_put": hit_rate_summary(n - up, n, reference_name="the rule", **kw),
        "repeat_last": hit_rate_summary(rep_hits, rep_n, reference_name="the rule", **kw),
    }
    if n:
        best_name, best_rate = max(
            ((k, out[k]["rate"]) for k in ("always_call", "always_put", "repeat_last")),
            key=lambda kv: kv[1],
        )
    else:
        best_name, best_rate = "none", 0.0
    out["best_baseline"] = best_name
    out["rule_beats_best_baseline"] = bool(n) and out["rule"]["rate"] > best_rate
    out["note"] = ("A gap of a few points is within noise at this sample size; "
                   "judge by the ranges, not the point rates.")
    return out


def breakeven_hit_rate(reward_to_risk: float, cost_in_risk_units: float = 0.0) -> float:
    """Hit rate needed to break even. cost is per trade, as a fraction of risk."""
    return (1 + cost_in_risk_units) / (1 + reward_to_risk)


def expected_value_per_trade(hit_rate: float, reward_to_risk: float,
                             risk_rupees: float = 2250.0,
                             cost_rupees: float = 0.0) -> float:
    """Average rupees per trade if every trade risks `risk_rupees`.

    cost_rupees = spread + charges per trade (paid win or lose).
    """
    win = reward_to_risk * risk_rupees - cost_rupees
    loss = risk_rupees + cost_rupees
    return hit_rate * win - (1 - hit_rate) * loss


def expected_value_range(hits: int, n: int, reward_to_risk: float,
                         risk_rupees: float = 2250.0,
                         cost_rupees: float = 0.0,
                         horizon_min: float | None = None, step_min: float = 5) -> dict:
    """EV per trade at the low / observed / high end of the hit-rate range."""
    h_eff, n_eff = effective_counts(hits, n, horizon_min, step_min)
    low, high = wilson_interval(h_eff, n_eff)
    rate = hits / n if n else 0.0
    f = lambda p: expected_value_per_trade(p, reward_to_risk, risk_rupees, cost_rupees)
    return {"low": f(low), "point": f(rate), "high": f(high),
            "breakeven_rate": breakeven_hit_rate(reward_to_risk, cost_rupees / risk_rupees)}


def calibration_check(claimed: float | None, inside_flags: Iterable[bool],
                      min_rows: int = MIN_ROWS_VERDICT,
                      horizon_min: float | None = None, step_min: float = 5) -> dict:
    """How often did a forecast range hold, and does that match what it claims?

    With claimed=None only the observed coverage and its range are returned.
    """
    flags = list(inside_flags)
    n, hits = len(flags), sum(1 for f in flags if f)
    h_eff, n_eff = effective_counts(hits, n, horizon_min, step_min)
    low, high = wilson_interval(h_eff, n_eff)
    observed = hits / n if n else 0.0
    if n_eff < min_rows:
        code, text = "too_few", f"Only {n_eff} independent windows ({n} forecasts) - too few to judge."
    elif claimed is None:
        code, text = "observed_only", "Observed coverage shown; no claimed rate set to compare with."
    elif high < claimed:
        code, text = "too_narrow", "Held less often than claimed - bands are too narrow."
    elif low > claimed:
        code, text = "too_wide", "Held more often than claimed - bands are wider than needed."
    else:
        code, text = "consistent", "Consistent with the claimed rate."
    return {"claimed": claimed, "observed": observed, "low": low, "high": high,
            "n": n, "n_effective": n_eff, "verdict": code, "text": text}


def bucket_report(rows: Iterable, key: Callable, success: Callable,
                  min_rows: int = MIN_ROWS_BUCKET,
                  horizon_min: float | None = None, step_min: float = 5) -> dict:
    """Hit rate per bucket (time slot, regime, expiry day...). Small buckets stay hidden."""
    groups: dict = defaultdict(lambda: [0, 0])
    for r in rows:
        g = groups[key(r)]
        g[1] += 1
        g[0] += 1 if success(r) else 0
    buckets = []
    for k in sorted(groups, key=str):
        hits, n = groups[k]
        if n < min_rows:
            buckets.append({"bucket": k, "n": n, "hidden": True,
                            "text": f"{n} rows - hidden until {min_rows}."})
        else:
            buckets.append({"bucket": k, "hidden": False,
                            **hit_rate_summary(hits, n, horizon_min=horizon_min, step_min=step_min)})
    shown = sum(1 for b in buckets if not b["hidden"])
    warning = ("With several buckets, one often looks good by chance. "
               "Confirm any promising bucket on new days before trusting it.") if shown > 1 else ""
    return {"buckets": buckets, "warning": warning}
