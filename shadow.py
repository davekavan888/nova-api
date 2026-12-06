"""Shadow log: extra columns on the signal log (regime, tags, pass/block decision, option money) and the
scheduled option-quote snapshots. The raw signal rows themselves are never deleted or changed, only tagged.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import rules as RU

IST = timezone(timedelta(hours=5, minutes=30))
HORIZONS = (5, 10, 15, 30)
SIGNAL_COLS = [
    ("rule_version", "TEXT"), ("status", "TEXT"), ("blocked_reason", "TEXT"), ("regime", "TEXT"), ("er_15", "REAL"),
    ("ib_high", "REAL"), ("ib_low", "REAL"), ("ib_width", "REAL"), ("ib_ratio", "REAL"),
    ("pre_breakout_nr4", "INTEGER"), ("sensex_aligned", "INTEGER"), ("time_bucket", "TEXT"), ("in_midday", "INTEGER"),
    ("gap_flag", "INTEGER"), ("is_expiry_day", "INTEGER"), ("opt_symbol", "TEXT"), ("opt_expiry", "TEXT"),
    ("opt_lot", "INTEGER"), ("opt_entry_ask", "REAL"), ("opt_entry_bid", "REAL"), ("opt_entry_ltp", "REAL"),
    ("opt_entry_oi", "REAL"), ("opt_spread_pct", "REAL"),
] + [(f"opt_exit_bid_{h}m", "REAL") for h in HORIZONS] + [(f"net_pnl_{h}m", "REAL") for h in HORIZONS]
ALLOWED = {name for name, _ in SIGNAL_COLS}


class ShadowLog:
    def __init__(self, store: Any) -> None:
        self.store = store

    def init(self) -> None:
        """Additive migration: adds columns if missing, never drops anything. Run after the signal log init."""
        with closing(self.store._conn()) as c:
            for table, cols in (("signals", SIGNAL_COLS), ("forecasts", [("rule_version", "TEXT")])):
                for name, typ in cols:
                    try:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
                    except sqlite3.OperationalError:
                        pass     # already there
            c.execute("""CREATE TABLE IF NOT EXISTS signal_quotes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, sid INTEGER NOT NULL, due_ts REAL NOT NULL,
                horizon INTEGER NOT NULL, strike INTEGER NOT NULL, side TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'due', tries INTEGER NOT NULL DEFAULT 0,
                bid REAL, ask REAL, ltp REAL, oi REAL)""")
            c.execute("CREATE INDEX IF NOT EXISTS ix_sq_status ON signal_quotes(status, due_ts)")
            c.commit()

    def stamp_forecast(self, fid: int) -> None:
        with closing(self.store._conn()) as c:
            c.execute("UPDATE forecasts SET rule_version=? WHERE id=?", (RU.RULE_VERSION, fid))
            c.commit()

    def get_signal(self, sid: int) -> Optional[Dict[str, Any]]:
        with closing(self.store._conn()) as c:
            cur = c.execute("SELECT * FROM signals WHERE id=?", (sid,))
            row = cur.fetchone()
            return dict(zip([d[0] for d in cur.description], row)) if row else None

    def set_tags(self, sid: int, cols: Dict[str, Any]) -> None:
        keys = [k for k in cols if k in ALLOWED]
        if not keys:
            return
        with closing(self.store._conn()) as c:
            c.execute(f"UPDATE signals SET {', '.join(k + '=?' for k in keys)} WHERE id=?", [cols[k] for k in keys] + [sid])
            c.commit()

    def last_passed_ts(self, direction: str, before_ts: float) -> Optional[float]:
        with closing(self.store._conn()) as c:
            r = c.execute("SELECT MAX(made_at) FROM signals WHERE status='PASSED' AND direction=? AND rule_version=? "
                          "AND made_at < ?", (direction, RU.RULE_VERSION, before_ts)).fetchone()
            return r[0] if r and r[0] else None

    # ---- scheduled option-quote snapshots ----------------------------------------------------------
    def schedule_quotes(self, sid: int, base_ts: float, strike: int, side: str) -> None:
        with closing(self.store._conn()) as c:
            for h in RU.CONFIG["quotes"]["snapshot_minutes"]:
                c.execute("INSERT INTO signal_quotes (sid, due_ts, horizon, strike, side) VALUES (?,?,?,?,?)",
                          (sid, base_ts + h * 60, h, strike, side))
            c.commit()

    def expire_old(self, now: float) -> None:
        with closing(self.store._conn()) as c:
            c.execute("UPDATE signal_quotes SET status='expired' WHERE status='due' AND due_ts < ?",
                      (now - RU.CONFIG["quotes"]["expire_after_sec"],))
            c.commit()

    def due_quotes(self, now: float, limit: int) -> List[Dict[str, Any]]:
        with closing(self.store._conn()) as c:
            cur = c.execute("SELECT id, sid, due_ts, horizon, strike, side FROM signal_quotes "
                            "WHERE status='due' AND due_ts <= ? ORDER BY due_ts LIMIT ?", (now, limit))
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]

    def finish_quote(self, row: Dict[str, Any], q: Optional[Dict[str, Any]]) -> bool:
        """Save one snapshot. A quote without a usable bid counts as a failed try (retried, then given up)."""
        ok = bool(q) and q.get("status") == "ok" and float(q.get("bid") or 0) > 0
        with closing(self.store._conn()) as c:
            if not ok:
                tries = c.execute("SELECT tries FROM signal_quotes WHERE id=?", (row["id"],)).fetchone()[0] + 1
                c.execute("UPDATE signal_quotes SET tries=?, status=? WHERE id=?",
                          (tries, "failed" if tries >= RU.CONFIG["quotes"]["max_tries"] else "due", row["id"]))
                c.commit()
                return False
            c.execute("UPDATE signal_quotes SET status='done', bid=?, ask=?, ltp=?, oi=? WHERE id=?",
                      (q.get("bid"), q.get("ask"), q.get("ltp"), q.get("oi"), row["id"]))
            sig = c.execute("SELECT opt_entry_ask, opt_lot FROM signals WHERE id=?", (row["sid"],)).fetchone()
            h = row["horizon"]
            if sig and sig[0] and sig[1] and h in HORIZONS:
                c.execute(f"UPDATE signals SET opt_exit_bid_{h}m=?, net_pnl_{h}m=? WHERE id=?",
                          (float(q["bid"]), RU.net_pnl(float(sig[0]), float(q["bid"]), int(sig[1])), row["sid"]))
            c.commit()
            return True

    # ---- summary for the Report Card ---------------------------------------------------------------
    def summary(self) -> Dict[str, Any]:
        with closing(self.store._conn()) as c:
            cur = c.execute("SELECT * FROM signals WHERE rule_version=?", (RU.RULE_VERSION,))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        out: Dict[str, Any] = {"rule_version": RU.RULE_VERSION, "total": len(rows), "by_status": {}, "reasons": {}, "horizons": {}}
        for r in rows:
            out["by_status"][r["status"] or "UNTAGGED"] = out["by_status"].get(r["status"] or "UNTAGGED", 0) + 1
            if r["blocked_reason"]:
                out["reasons"][r["blocked_reason"]] = out["reasons"].get(r["blocked_reason"], 0) + 1
        need = RU.CONFIG["stats"]["min_independent"]
        for h in HORIZONS:
            block: Dict[str, Any] = {}
            for label, status in (("passed", "PASSED"), ("blocked", "BLOCKED_SHADOW")):
                graded = [r for r in rows if r["status"] == status and r[f"net_pnl_{h}m"] is not None]
                by_day: Dict[str, List[float]] = {}
                for r in graded:
                    day = datetime.fromtimestamp(r["made_at"], IST).strftime("%Y-%m-%d")
                    by_day.setdefault(day, []).append(r[f"net_pnl_{h}m"])
                n = len(graded)
                mean = round(sum(r[f"net_pnl_{h}m"] for r in graded) / n, 2) if n else None
                ci = RU.bootstrap_ci(by_day) if label == "passed" else None
                block[label] = {"n": n, "days": len(by_day), "mean_net_pnl": mean,
                                "ci_low": ci[0] if ci else None, "ci_high": ci[1] if ci else None}
            p = block["passed"]
            p["sample_status"] = "SAMPLE_TOO_SMALL" if p["n"] < need else "OK"
            p["edge"] = ("Plausible" if p["n"] >= need and p["ci_low"] is not None and p["ci_low"] > 0
                         else "Not shown yet" if p["n"] < need else "Not plausible")
            out["horizons"][str(h)] = block
        out["independent_needed"] = need
        return out
