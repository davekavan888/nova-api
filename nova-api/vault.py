"""NOVA data vault: your own permanent store of candles, flows, events and day summaries.

What this is: a SQLite file that keeps everything you collect so it can be tested later
(backtests, ORB statistics, "days like today" lookups) and summarised for the AI chat.
What this is NOT: a model that trains itself. The AI does not get smarter by storing data;
YOU get smarter because stored data lets you test rules honestly.

Data rules: no scraping. Candles come from your Angel SmartAPI history; FII/DII comes from
the CSV you download by hand from NSE (or any licensed source); events you type in.
Needs a Railway Volume at DATA_DIR so the file survives redeploys.
"""
from __future__ import annotations

import csv
import io
import math
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

DATA_DIR = os.environ.get("DATA_DIR", "./data")
DB_FILE = "nova_vault.db"
IMPACT = {"LOW": 1, "MEDIUM": 2, "HIGH": 3}


class Vault:
    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or os.path.join(DATA_DIR, DB_FILE)

    def _conn(self) -> sqlite3.Connection:
        d = os.path.dirname(self.db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        c = sqlite3.connect(self.db_path, timeout=30.0)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL;")
        c.execute("PRAGMA busy_timeout=30000;")
        return c

    def init(self) -> None:
        with closing(self._conn()) as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS candles (
                symbol TEXT NOT NULL, ts TEXT NOT NULL,
                o REAL NOT NULL, h REAL NOT NULL, l REAL NOT NULL, c REAL NOT NULL, v REAL DEFAULT 0,
                PRIMARY KEY (symbol, ts));
            CREATE TABLE IF NOT EXISTS flows (
                date TEXT PRIMARY KEY,
                fii_buy REAL, fii_sell REAL, fii_net REAL,
                dii_buy REAL, dii_sell REAL, dii_net REAL,
                source TEXT, imported_at TEXT);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, name TEXT NOT NULL,
                impact TEXT NOT NULL CHECK (impact IN ('LOW','MEDIUM','HIGH')), note TEXT,
                UNIQUE(date, name));
            CREATE TABLE IF NOT EXISTS notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, text TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS ai_usage (date TEXT PRIMARY KEY, count INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS ix_candles_sym_ts ON candles(symbol, ts);
            """)

    # ------------------------------------------------------------------ candles
    def upsert_candles(self, symbol: str, rows: Iterable[Iterable[Any]]) -> int:
        """rows: [ts_iso, open, high, low, close, volume] - the shape Angel's getCandleData returns.
        Safe to re-run: same (symbol, ts) is overwritten, never duplicated."""
        clean: List[Tuple] = []
        for r in rows:
            r = list(r)
            if len(r) < 5:
                continue
            try:
                ts, o, h, l, c = str(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])
                v = float(r[5]) if len(r) > 5 and r[5] is not None else 0.0
            except (TypeError, ValueError):
                continue
            if not all(math.isfinite(x) for x in (o, h, l, c)) or min(o, h, l, c) <= 0 or h < l:
                continue
            clean.append((symbol, ts, o, h, l, c, v))
        with closing(self._conn()) as c:
            c.executemany("INSERT OR REPLACE INTO candles VALUES (?,?,?,?,?,?,?)", clean)
            c.commit()
        return len(clean)

    def day_candles(self, symbol: str, date: str) -> List[sqlite3.Row]:
        with closing(self._conn()) as c:
            return c.execute("SELECT * FROM candles WHERE symbol=? AND substr(ts,1,10)=? ORDER BY ts",
                             (symbol, date)).fetchall()

    def stored_days(self, symbol: str) -> List[str]:
        with closing(self._conn()) as c:
            return [r[0] for r in c.execute(
                "SELECT DISTINCT substr(ts,1,10) d FROM candles WHERE symbol=? ORDER BY d", (symbol,))]

    # ------------------------------------------------------------ day summaries
    def day_summary(self, symbol: str, date: str) -> Optional[Dict[str, Any]]:
        rows = self.day_candles(symbol, date)
        if not rows:
            return None
        o, c_ = rows[0]["o"], rows[-1]["c"]
        hi, lo = max(r["h"] for r in rows), min(r["l"] for r in rows)
        days = self.stored_days(symbol)
        prev = [d for d in days if d < date]
        gap = None
        prev_ret = None
        if prev:
            pr = self.day_candles(symbol, prev[-1])
            if pr:
                gap = round((o - pr[-1]["c"]) / pr[-1]["c"] * 100, 3)
                prev_ret = round((pr[-1]["c"] - pr[0]["o"]) / pr[0]["o"] * 100, 3)
        orb = [r for r in rows if "09:15" <= r["ts"][11:16] < "09:30"]
        orb_hi = max((r["h"] for r in orb), default=None)
        orb_lo = min((r["l"] for r in orb), default=None)
        brk = "NONE"
        if orb_hi is not None:
            for r in rows:
                if r["ts"][11:16] >= "09:30":
                    if r["c"] > orb_hi:
                        brk = "UP"; break
                    if r["c"] < orb_lo:
                        brk = "DOWN"; break
        held = None
        if brk == "UP":
            held = c_ > orb_hi
        elif brk == "DOWN":
            held = c_ < orb_lo
        return {"symbol": symbol, "date": date, "open": o, "high": hi, "low": lo, "close": c_,
                "gap_pct": gap, "prev_day_ret_pct": prev_ret,
                "range_pct": round((hi - lo) / o * 100, 3), "ret_pct": round((c_ - o) / o * 100, 3),
                "orb_high": orb_hi, "orb_low": orb_lo, "orb_break": brk, "orb_break_held": held,
                "candles": len(rows)}

    def orb_stats(self, symbol: str) -> Dict[str, Any]:
        """How often did the first ORB break (after 9:30) stay broken at the close? Pure history."""
        up = dn = held_up = held_dn = none = 0
        for d in self.stored_days(symbol):
            s = self.day_summary(symbol, d)
            if not s or s["orb_high"] is None:
                continue
            if s["orb_break"] == "UP":
                up += 1; held_up += bool(s["orb_break_held"])
            elif s["orb_break"] == "DOWN":
                dn += 1; held_dn += bool(s["orb_break_held"])
            else:
                none += 1
        n = up + dn + none
        out = {"days": n, "up_breaks": up, "up_held": held_up, "down_breaks": dn,
               "down_held": held_dn, "no_break": none}
        out["note"] = ("history too short to trust (under 60 days)" if n < 60
                       else "enough days for a first look; still not proof of edge")
        return out

    # -------------------------------------------------------------------- flows
    def add_flows(self, date: str, fii_net: float, dii_net: float, fii_buy: Optional[float] = None,
                  fii_sell: Optional[float] = None, dii_buy: Optional[float] = None,
                  dii_sell: Optional[float] = None, source: str = "manual") -> None:
        for n, v in (("fii_net", fii_net), ("dii_net", dii_net)):
            if not (isinstance(v, (int, float)) and math.isfinite(v)):
                raise ValueError(f"{n} must be a finite number")
        _parse_date(date)
        with closing(self._conn()) as c:
            c.execute("INSERT OR REPLACE INTO flows VALUES (?,?,?,?,?,?,?,?,?)",
                      (date, fii_buy, fii_sell, fii_net, dii_buy, dii_sell, dii_net, source,
                       datetime.now().isoformat(timespec="seconds")))
            c.commit()

    def import_fii_dii_csv(self, text: str, source: str = "NSE csv (manual download)") -> Dict[str, Any]:
        """Import the FII/DII CSV you download by hand. Header matching is tolerant: it looks for
        category / date / buy / sell / net columns. Rows it cannot read are reported, not guessed."""
        reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
        rows = [r for r in reader if any(x.strip() for x in r)]
        if not rows:
            return {"imported": 0, "skipped": 0, "errors": ["empty file"]}
        header = [h.strip().lower() for h in rows[0]]

        def col(*keys: str) -> Optional[int]:
            for i, h in enumerate(header):
                if all(k in h for k in keys):
                    return i
            return None

        i_cat, i_date = col("categ"), col("date")
        i_buy, i_sell, i_net = col("buy"), col("sell"), col("net")
        if None in (i_cat, i_date, i_net):
            return {"imported": 0, "skipped": len(rows) - 1,
                    "errors": ["could not find Category / Date / Net columns - send me a sample file"]}
        by_date: Dict[str, Dict[str, Tuple[Optional[float], Optional[float], float]]] = {}
        skipped, errors = 0, []
        for r in rows[1:]:
            try:
                cat = r[i_cat].strip().upper()
                d = _parse_date(r[i_date]).isoformat()
                net = _num(r[i_net])
                buy = _num(r[i_buy]) if i_buy is not None else None
                sell = _num(r[i_sell]) if i_sell is not None else None
                who = "FII" if ("FII" in cat or "FPI" in cat) else "DII" if "DII" in cat else None
                if who is None or net is None:
                    raise ValueError(f"unknown category/net: {r}")
                by_date.setdefault(d, {})[who] = (buy, sell, net)
            except (ValueError, IndexError) as e:
                skipped += 1
                if len(errors) < 5:
                    errors.append(str(e))
        n = 0
        for d, v in by_date.items():
            if "FII" in v and "DII" in v:
                f, g = v["FII"], v["DII"]
                self.add_flows(d, f[2], g[2], f[0], f[1], g[0], g[1], source)
                n += 1
            else:
                skipped += 1
                errors.append(f"{d}: need both FII and DII rows")
        return {"imported": n, "skipped": skipped, "errors": errors[:5]}

    def recent_flows(self, date: str, n: int = 5) -> List[sqlite3.Row]:
        with closing(self._conn()) as c:
            return c.execute("SELECT * FROM flows WHERE date<=? ORDER BY date DESC LIMIT ?", (date, n)).fetchall()

    # ------------------------------------------------------------------- events
    def add_event(self, date: str, name: str, impact: str = "MEDIUM", note: str = "") -> None:
        _parse_date(date)
        with closing(self._conn()) as c:
            c.execute("INSERT OR REPLACE INTO events (date, name, impact, note) VALUES (?,?,?,?)",
                      (date, name.strip()[:120], impact.upper(), note[:300]))
            c.commit()

    def event_risk(self, date: str, lookahead_days: int = 2) -> Dict[str, Any]:
        """Scheduled events only (you enter them). Unscheduled shocks cannot be predicted."""
        _parse_date(date)
        with closing(self._conn()) as c:
            evs = c.execute("SELECT date, name, impact, note FROM events WHERE date>=? AND date<=date(?, ?) "
                            "ORDER BY date", (date, date, f"+{int(lookahead_days)} day")).fetchall()
        level = max((IMPACT[e["impact"]] for e in evs), default=0)
        advice = {0: "no scheduled event in the window",
                  1: "minor event - normal rules",
                  2: "medium event - consider smaller size, avoid trading right before the release",
                  3: "high-impact event - desk rule: stand aside or trade minimum size"}[level]
        return {"date": date, "level": level, "events": [dict(e) for e in evs], "advice": advice}

    # ------------------------------------------------------------- similar days
    def similar_days(self, symbol: str, date: str, k: int = 5) -> Dict[str, Any]:
        """Past days that opened like today (gap, previous-day move, FII direction). Descriptive only."""
        today = self.day_summary(symbol, date)
        days = self.stored_days(symbol)
        out: Dict[str, Any] = {"history_days": len(days), "neighbors": []}
        if not today or today["gap_pct"] is None:
            out["warning"] = "not enough stored history for this date"
            return out
        fl = {r["date"]: r["fii_net"] for r in self.recent_flows(date, 4000)}
        t_fii = fl.get(date)
        scored = []
        for d in days:
            if d >= date:
                continue
            s = self.day_summary(symbol, d)
            if not s or s["gap_pct"] is None or s["prev_day_ret_pct"] is None:
                continue
            dist = abs(s["gap_pct"] - today["gap_pct"]) + abs(s["prev_day_ret_pct"] - (today["prev_day_ret_pct"] or 0))
            if t_fii is not None and d in fl and fl[d] is not None and (fl[d] > 0) != (t_fii > 0):
                dist += 1.0
            scored.append((dist, s))
        scored.sort(key=lambda x: x[0])
        out["neighbors"] = [{"date": s["date"], "gap_pct": s["gap_pct"], "ret_pct": s["ret_pct"],
                             "orb_break": s["orb_break"]} for _, s in scored[:k]]
        out["warning"] = (f"only {len(days)} stored days - treat these as anecdotes, not evidence"
                          if len(days) < 250 else "descriptive only; similar is not the same")
        return out

    # ---------------------------------------------------------------- AI context
    def build_ai_context(self, symbol: str, date: str, desk_state: Optional[Dict[str, Any]] = None) -> str:
        """Compact plain-text facts for the chat. Everything the AI may use is in here."""
        L = [f"DATE {date}  SYMBOL {symbol}"]
        if desk_state:
            L.append("DESK STATE: " + ", ".join(f"{k}={v}" for k, v in desk_state.items()))
        s = self.day_summary(symbol, date)
        if s:
            L.append(f"TODAY: open {s['open']:.1f} high {s['high']:.1f} low {s['low']:.1f} close {s['close']:.1f}; "
                     f"gap {s['gap_pct']}% range {s['range_pct']}% ORB {s['orb_low']}-{s['orb_high']} break {s['orb_break']}")
        else:
            L.append("TODAY: no stored candles")
        fl = self.recent_flows(date, 5)
        if fl:
            L.append("FII/DII net (Rs crore, newest first; published after close, so lagging): " +
                     "; ".join(f"{r['date']} FII {r['fii_net']:+.0f} DII {r['dii_net']:+.0f}" for r in fl))
        else:
            L.append("FII/DII: none stored")
        ev = self.event_risk(date, 2)
        L.append(f"EVENTS next 2 days: {ev['advice']}" + ("".join(f" | {e['date']} {e['name']} ({e['impact']})" for e in ev["events"])))
        st = self.orb_stats(symbol)
        L.append(f"ORB HISTORY: {st['days']} days, up-breaks {st['up_breaks']} (held {st['up_held']}), "
                 f"down-breaks {st['down_breaks']} (held {st['down_held']}) - {st['note']}")
        sim = self.similar_days(symbol, date)
        if sim["neighbors"]:
            L.append("SIMILAR PAST OPENS: " + "; ".join(f"{n['date']} ret {n['ret_pct']}% ({n['orb_break']})" for n in sim["neighbors"])
                     + f" | WARNING: {sim['warning']}")
        return "\n".join(L)

    # ---------------------------------------------------------------- cost cap
    def use_ai_quota(self, date: str, cap: int) -> bool:
        """Atomically count one AI question for the day. False if the daily cap is already reached."""
        with closing(self._conn()) as c:
            c.isolation_level = None
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT count FROM ai_usage WHERE date=?", (date,)).fetchone()
            n = row["count"] if row else 0
            if n >= cap:
                c.execute("ROLLBACK")
                return False
            c.execute("INSERT OR REPLACE INTO ai_usage VALUES (?,?)", (date, n + 1))
            c.execute("COMMIT")
            return True


def _parse_date(s: str):
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%b-%y", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unrecognised date: {s!r}")


def _num(s: str) -> Optional[float]:
    s = re.sub(r"[,\s₹]", "", s or "")
    if s in ("", "-"):
        return None
    return float(s)
