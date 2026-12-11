"""Historical 1-minute candles from Angel One's getCandleData, saved in SQLite.

Why: it gives real highs and lows, SENSEX history, and months of days to test the filters on while the live paper
test keeps running. It only fills the history table. It never places orders and it never runs while the market is open.
Limits are unverified, so chunks stay at 7 calendar days (about 1,900 bars, under the lowest cap people report) and
a probe call checks what the broker really allows.
"""
from __future__ import annotations

import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

IST = timezone(timedelta(hours=5, minutes=30))
TOKENS = {"NIFTY": ("NSE", "99926000"), "SENSEX": ("BSE", "99919000")}
CHUNK_CALENDAR_DAYS = 7
CALL_GAP_SEC = 1.3
BACKOFF_SEC = (5, 15, 45)
SHORT_DAY_BARS = 360          # a normal day has 375 one-minute bars

Row = Tuple[float, float, float, float, float, float]


def parse_rows(data: Any) -> List[Row]:
    out: List[Row] = []
    for r in data or []:
        try:
            dt = datetime.fromisoformat(str(r[0]))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=IST)
            out.append((dt.timestamp(), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]) if len(r) > 5 else 0.0))
        except (ValueError, IndexError, TypeError):
            continue
    return out


def fetch_chunk(api: Any, symbol: str, d0: date, d1: date) -> List[Row]:
    exch, token = TOKENS[symbol]
    res = api.getCandleData({"exchange": exch, "symboltoken": token, "interval": "ONE_MINUTE",
                             "fromdate": f"{d0:%Y-%m-%d} 09:15", "todate": f"{d1:%Y-%m-%d} 15:30"})
    if not isinstance(res, dict) or not res.get("status"):
        raise RuntimeError(str((res or {}).get("message") if isinstance(res, dict) else res)[:80] or "no data")
    return parse_rows(res.get("data"))


class CandleStore:
    def __init__(self, store: Any) -> None:
        self.store = store

    def init(self) -> None:
        with closing(self.store._conn()) as c:
            c.execute("CREATE TABLE IF NOT EXISTS candles (symbol TEXT NOT NULL, ts REAL NOT NULL, o REAL, h REAL, l REAL, c REAL, v REAL, "
                      "PRIMARY KEY (symbol, ts))")
            c.execute("CREATE TABLE IF NOT EXISTS holdout_unlocks (id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, rule_version TEXT, note TEXT)")
            c.commit()

    def save(self, symbol: str, rows: List[Row]) -> int:
        with closing(self.store._conn()) as c:
            before = c.total_changes
            c.executemany("INSERT OR IGNORE INTO candles (symbol, ts, o, h, l, c, v) VALUES (?,?,?,?,?,?,?)", [(symbol,) + tuple(r) for r in rows])
            c.commit()
            return c.total_changes - before

    def days(self, symbol: str) -> Dict[str, List[Tuple[int, float, float, float, float]]]:
        """day -> [(minute of day, open, high, low, close)] in time order."""
        with closing(self.store._conn()) as c:
            rows = c.execute("SELECT ts, o, h, l, c FROM candles WHERE symbol=? ORDER BY ts", (symbol,)).fetchall()
        out: Dict[str, List[Tuple[int, float, float, float, float]]] = {}
        for ts, o, h, l, cl in rows:
            dt = datetime.fromtimestamp(ts, IST)
            out.setdefault(dt.strftime("%Y-%m-%d"), []).append((dt.hour * 60 + dt.minute, o, h, l, cl))
        return out

    def summary(self, symbol: str) -> Dict[str, Any]:
        d = self.days(symbol)
        names = sorted(d)
        short = [n for n in names if len(d[n]) < SHORT_DAY_BARS]
        return {"days": len(names), "bars": sum(len(v) for v in d.values()), "first": names[0] if names else None,
                "last": names[-1] if names else None, "short_days": len(short), "short_examples": short[:5]}


def _last_weekday_before_today(today: date) -> date:
    d = today - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def probe(get_api: Callable[[], Any], sleep: Callable[[float], None] = time.sleep, end: Optional[date] = None) -> Dict[str, Any]:
    """Ask for 1, 7, 15 and 30 calendar days of NIFTY 1-minute candles and report what the broker really returns."""
    api = get_api()
    end = end or _last_weekday_before_today(datetime.now(IST).date())
    results = []
    for n in (1, 7, 15, 30):
        d0 = end - timedelta(days=n - 1)
        try:
            rows = fetch_chunk(api, "NIFTY", d0, end)
            results.append({"calendar_days": n, "from": str(d0), "to": str(end), "rows": len(rows),
                            "first": datetime.fromtimestamp(rows[0][0], IST).strftime("%Y-%m-%d %H:%M") if rows else None,
                            "last": datetime.fromtimestamp(rows[-1][0], IST).strftime("%Y-%m-%d %H:%M") if rows else None})
        except Exception as e:
            results.append({"calendar_days": n, "from": str(d0), "to": str(end), "error": f"{type(e).__name__}: {str(e)[:80]}"})
        sleep(CALL_GAP_SEC)
    return {"results": results, "note": "If a bigger window returns fewer rows than expected, keep the 7-day chunks. Nothing was saved by this test."}


class Backfiller:
    def __init__(self, store: CandleStore, get_api: Callable[[], Any], is_market_open: Callable[[], bool],
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.store, self.get_api, self.is_market_open, self.sleep = store, get_api, is_market_open, sleep
        self._guard = threading.Lock()
        self.thread: Optional[threading.Thread] = None
        self.state: Dict[str, Any] = {"running": False, "started": None, "finished": None, "done": 0, "total": 0,
                                      "rows_saved": 0, "errors": [], "note": ""}

    def start(self, days: int, symbols: Tuple[str, ...] = ("NIFTY", "SENSEX")) -> bool:
        with self._guard:
            if self.state["running"]:
                return False
            self.state = {"running": True, "started": time.time(), "finished": None, "done": 0, "total": 0, "rows_saved": 0, "errors": [], "note": ""}
        self.thread = threading.Thread(target=self._run, args=(days, symbols), daemon=True)
        self.thread.start()
        return True

    def _run(self, days: int, symbols: Tuple[str, ...]) -> None:
        try:
            now = datetime.now(IST)
            end = now.date() if now.hour * 60 + now.minute > 15 * 60 + 35 else now.date() - timedelta(days=1)
            start = end - timedelta(days=days)
            windows: List[Tuple[date, date]] = []
            cur = start
            while cur <= end:
                windows.append((cur, min(cur + timedelta(days=CHUNK_CALENDAR_DAYS - 1), end)))
                cur += timedelta(days=CHUNK_CALENDAR_DAYS)
            windows.reverse()                      # newest first, so the most useful days arrive first
            self.state["total"] = len(windows) * len(symbols)
            api = self.get_api()
            for sym in symbols:
                for d0, d1 in windows:
                    if self.is_market_open():
                        self.state["note"] = "Stopped: the market opened. Start again after the close."
                        return
                    rows = None
                    for attempt, wait in enumerate((0,) + BACKOFF_SEC):
                        if wait:
                            self.sleep(wait)
                        try:
                            rows = fetch_chunk(api, sym, d0, d1)
                            break
                        except Exception as e:
                            if attempt == len(BACKOFF_SEC):
                                self.state["errors"].append(f"{sym} {d0}..{d1}: {type(e).__name__} {str(e)[:60]}")
                    if rows:
                        self.state["rows_saved"] += self.store.save(sym, rows)
                    self.state["done"] += 1
                    self.sleep(CALL_GAP_SEC)
            self.state["note"] = "Finished."
        except Exception as e:
            self.state["errors"].append(f"run failed: {type(e).__name__} {str(e)[:80]}")
        finally:
            self.state["running"] = False
            self.state["finished"] = time.time()

    def status(self) -> Dict[str, Any]:
        out = dict(self.state)
        out["errors"] = list(self.state["errors"])[-8:]
        out["nifty"] = self.store.summary("NIFTY")
        out["sensex"] = self.store.summary("SENSEX")
        return out
