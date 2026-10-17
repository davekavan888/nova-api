"""30-day report: CSV export, fail reasons, rule-based suggestions, and an optional capped AI review.

No predictions are made here. It only describes what already happened.
"""
from __future__ import annotations

import csv
import io
import os
import sqlite3
import statistics
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

IST = timezone(timedelta(hours=5, minutes=30))
MIN_GROUP = 30          # below this, no suggestion is made (not enough data)
FAIL_RATE_FLAG = 0.60   # a group failing this often gets a suggestion
AI_MONTHLY_LIMIT = int(os.environ.get("NOVA_AI_REVIEWS_MONTH", "6"))
AI_MODEL = os.environ.get("NOVA_AI_MODEL", "claude-haiku-5-5")


def _bucket(epoch: float) -> str:
    t = datetime.fromtimestamp(epoch, IST).strftime("%H:%M")
    if t < "10:00":
        return "09:15-10:00"
    if t < "13:00":
        return "10:00-13:00"
    return "13:00-15:30"


def build_rows(scored: List[Dict[str, Any]], days: int, now: float) -> List[Dict[str, Any]]:
    cutoff = now - days * 86400
    rows = []
    for r in scored:
        if r["made_at"] < cutoff or r["status"] != "scored":
            continue
        if r["actual"] is None:
            continue
        range_yes = bool(r["inside"])
        direction_yes = (r["actual"] > r["base"]) if r["direction"] == "CALL" else (r["actual"] < r["base"])
        rows.append({
            "made_ist": datetime.fromtimestamp(r["made_at"], IST).strftime("%Y-%m-%d %H:%M"),
            "horizon": r["horizon"],
            "direction": r["direction"],
            "base": round(r["base"], 2),
            "lo": round(r["lo"], 2),
            "hi": round(r["hi"], 2),
            "width": round(r["width"], 2),
            "actual": round(r["actual"], 2),
            "range_yes": range_yes,
            "direction_yes": bool(direction_yes),
            "bucket": _bucket(r["made_at"]),
        })
    # narrow = width below half the median width for that horizon
    medians = {}
    for h in {x["horizon"] for x in rows}:
        medians[h] = statistics.median([x["width"] for x in rows if x["horizon"] == h])
    for x in rows:
        reasons = []
        if not x["range_yes"]:
            reasons.append("ran above range" if x["actual"] > x["hi"] else "fell below range")
            if x["width"] < 0.5 * medians[x["horizon"]]:
                reasons.append("narrow range")
        if not x["direction_yes"]:
            reasons.append("direction wrong")
        x["fail_reasons"] = "; ".join(reasons)
        x["result"] = "YES" if (x["range_yes"] and x["direction_yes"]) else "NO"
    return rows


def to_csv(rows: List[Dict[str, Any]]) -> str:
    cols = ["made_ist", "horizon", "direction", "base", "lo", "hi", "width", "actual",
            "range_yes", "direction_yes", "result", "bucket", "fail_reasons"]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    for r in rows:
        w.writerow({c: (("YES" if r[c] else "NO") if isinstance(r[c], bool) and c in ("range_yes", "direction_yes") else r[c])
                    for c in cols})
    return buf.getvalue()


def analyse(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(rows)
    out: Dict[str, Any] = {"total": total, "by_horizon": {}, "groups": [], "suggestions": []}
    if total == 0:
        out["message"] = "No finished predictions in this period yet."
        return out
    for h in sorted({x["horizon"] for x in rows}):
        hs = [x for x in rows if x["horizon"] == h]
        yes = sum(1 for x in hs if x["result"] == "YES")
        out["by_horizon"][str(h)] = {"n": len(hs), "yes": yes, "no": len(hs) - yes,
                                    "yes_rate": round(yes / len(hs), 3)}
    for h in sorted({x["horizon"] for x in rows}):
        for b in ["09:15-10:00", "10:00-13:00", "13:00-15:30"]:
            g = [x for x in rows if x["horizon"] == h and x["bucket"] == b]
            if not g:
                continue
            fails = [x for x in g if x["result"] == "NO"]
            rate = len(fails) / len(g)
            reason_counts: Dict[str, int] = {}
            for x in fails:
                for reason in x["fail_reasons"].split("; "):
                    if reason:
                        reason_counts[reason] = reason_counts.get(reason, 0) + 1
            group = {"horizon": h, "window": b, "n": len(g), "no_rate": round(rate, 3),
                     "top_reasons": sorted(reason_counts.items(), key=lambda kv: -kv[1])[:3]}
            out["groups"].append(group)
            if len(g) < MIN_GROUP:
                continue
            if rate >= FAIL_RATE_FLAG:
                top = group["top_reasons"][0][0] if group["top_reasons"] else "mixed"
                out["suggestions"].append(
                    f"{h} min predictions in {b} failed {round(rate*100)}% of the time ({len(g)} checked). "
                    f"Most common reason: {top}. Consider skipping signals for this window and horizon.")
    if not out["suggestions"]:
        out["suggestions"].append("No group has enough failures to suggest a change yet. Keep collecting data.")
    return out


class ReviewBudget:
    """Counts AI reviews per calendar month, so the monthly cap is enforced on the server."""
    def __init__(self, db_path: str) -> None:
        self.db_path = db_path

    def _conn(self):
        d = os.path.dirname(self.db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        return sqlite3.connect(self.db_path, timeout=30)

    def init(self) -> None:
        with closing(self._conn()) as c:
            c.execute("CREATE TABLE IF NOT EXISTS ai_reviews (month TEXT PRIMARY KEY, count INTEGER NOT NULL)")
            c.commit()

    def try_use(self, month: str) -> bool:
        with closing(self._conn()) as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT count FROM ai_reviews WHERE month=?", (month,)).fetchone()
            n = row[0] if row else 0
            if n >= AI_MONTHLY_LIMIT:
                c.execute("ROLLBACK")
                return False
            c.execute("INSERT OR REPLACE INTO ai_reviews (month, count) VALUES (?,?)", (month, n + 1))
            c.execute("COMMIT")
            return True


REVIEW_SYSTEM = """You review a personal trading desk's past predictions. You only describe what happened.
Rules: use ONLY the numbers in the SUMMARY. Never predict the market or suggest a trade.
Explain the main patterns in plain English, then give up to three short, practical suggestions
about when to trust or skip signals. Under 180 words. End with: "Decision support only, not investment advice."
"""


def ai_review(summary: Dict[str, Any], client: Any) -> str:
    import json
    msg = client.messages.create(
        model=AI_MODEL,
        max_tokens=450,
        system=REVIEW_SYSTEM,
        messages=[{"role": "user", "content": "SUMMARY\n" + json.dumps(summary, default=str)[:12000]}],
    )
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
