"""Persistent, atomic risk controls for a personal Nifty options desk.

Design rules
  * The module owns its OWN tables (desk_trades, system_state, risk_audit) so it never
    depends on guessing your existing journal schema.
  * "Check limits" and "insert trade" happen in ONE BEGIN IMMEDIATE transaction, so
    concurrent signals cannot both pass.
  * Open-position risk is computed INSIDE the transaction from stored stop-loss risk
    (worst case), so there is no stale caller-supplied number to forget.
  * Closing a trade is ALWAYS allowed (kill switch never traps you in a position).
  * A DB trigger blocks inserts while the kill switch is engaged, even from other code.
  * Daily loss limit is OFF by default (the owner chose per-trade, max open, trade count
    and loss-streak limits instead). Pass max_daily_loss_pct to turn it back on.
  * All methods are synchronous. In FastAPI use plain `def` routes (threadpool) or
    asyncio.to_thread - never call them directly inside `async def`.
  * Requires a Railway Volume mounted at DATA_DIR, otherwise a redeploy wipes everything.
"""
from __future__ import annotations

import math
import os
import sqlite3
from contextlib import closing
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from costs import net_option_pnl, option_costs, validate_qty

IST = timezone(timedelta(hours=5, minutes=30))   # India has no DST
DATA_DIR = os.environ.get("DATA_DIR", "./data")
DB_FILE = "nova_risk.db"


def now_ist() -> datetime:
    return datetime.now(IST)


class RiskGuard:
    def __init__(
        self,
        capital: float,
        max_risk_per_trade_pct: float = 1.5,
        max_daily_loss_pct: Optional[float] = None,   # None = no daily rupee/percentage limit
        max_trades_per_day: int = 4,
        max_open_positions: int = 1,
        max_consecutive_losses: int = 3,
        enforce_window: bool = True,
        window_start: dtime = dtime(9, 20),
        window_end: dtime = dtime(15, 0),
        db_path: Optional[str] = None,
        clock: Callable[[], datetime] = now_ist,
    ):
        if not (isinstance(capital, (int, float)) and math.isfinite(capital) and capital > 0):
            raise ValueError("capital must be a positive number (money you can afford to lose entirely)")
        if not (0 < max_risk_per_trade_pct <= 5):
            raise ValueError("max_risk_per_trade_pct must be in (0, 5]")
        if max_daily_loss_pct is not None:
            if not (0 < max_daily_loss_pct <= 10):
                raise ValueError("max_daily_loss_pct must be in (0, 10] or None")
            if max_daily_loss_pct < max_risk_per_trade_pct:
                raise ValueError("daily loss limit cannot be smaller than per-trade risk")
        for n, v in (("max_trades_per_day", max_trades_per_day),
                     ("max_open_positions", max_open_positions),
                     ("max_consecutive_losses", max_consecutive_losses)):
            if not isinstance(v, int) or v < 1:
                raise ValueError(f"{n} must be an integer >= 1")
        self.capital = float(capital)
        self.max_risk_per_trade = round(capital * max_risk_per_trade_pct / 100.0, 2)
        self.max_daily_loss = (round(capital * max_daily_loss_pct / 100.0, 2)
                               if max_daily_loss_pct is not None else None)
        self.max_trades_per_day = max_trades_per_day
        self.max_open_positions = max_open_positions
        self.max_consecutive_losses = max_consecutive_losses
        self.enforce_window = enforce_window
        self.window_start, self.window_end = window_start, window_end
        self.db_path = db_path or os.path.join(DATA_DIR, DB_FILE)
        self.clock = clock

    # ------------------------------------------------------------------ plumbing
    def _conn(self) -> sqlite3.Connection:
        d = os.path.dirname(self.db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        c = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)  # manual txns
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL;")
        c.execute("PRAGMA busy_timeout=30000;")
        return c

    def init_schema(self) -> None:
        """Run once at app startup."""
        with closing(self._conn()) as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS system_state (
                key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT);
            CREATE TABLE IF NOT EXISTS risk_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,
                event TEXT NOT NULL, detail TEXT);
            CREATE TABLE IF NOT EXISTS desk_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL CHECK (direction IN ('CALL','PUT')),
                entry_price REAL NOT NULL CHECK (entry_price > 0),
                stop_price REAL NOT NULL CHECK (stop_price > 0),
                target_price REAL NOT NULL,
                qty INTEGER NOT NULL CHECK (qty > 0),
                lot_size INTEGER NOT NULL CHECK (lot_size > 0),
                risk_amount REAL NOT NULL CHECK (risk_amount >= 0),
                status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','CLOSED')),
                exit_price REAL, gross_pnl REAL, costs REAL,
                net_pnl REAL NOT NULL DEFAULT 0,
                close_reason TEXT, signal_note TEXT,
                trade_date TEXT NOT NULL, opened_at TEXT NOT NULL, closed_at TEXT);
            CREATE INDEX IF NOT EXISTS ix_trades_date_status ON desk_trades(trade_date, status);
            CREATE TRIGGER IF NOT EXISTS guard_kill_switch
            BEFORE INSERT ON desk_trades
            WHEN (SELECT value FROM system_state WHERE key='KILL_SWITCH') = 'ENGAGED'
            BEGIN SELECT RAISE(ABORT, 'Kill switch ENGAGED'); END;
            """)

    def _audit(self, event: str, detail: str) -> None:
        try:
            with closing(self._conn()) as c:
                c.execute("INSERT INTO risk_audit (ts, event, detail) VALUES (?,?,?)",
                          (self.clock().isoformat(), event, detail))
        except sqlite3.Error:
            pass  # auditing must never break trading logic

    def _in_window(self, t: datetime) -> bool:
        if not self.enforce_window:
            return True
        if t.weekday() >= 5:
            return False
        return self.window_start <= t.time() <= self.window_end

    # --------------------------------------------------------------- core actions
    def try_open_trade(
        self, symbol: str, direction: str, entry_price: float, stop_price: float,
        target_price: float, qty: int, lot_size: int, note: str = "",
    ) -> Tuple[bool, str, Optional[int]]:
        """Atomically check every limit and insert the trade. Prices are option premiums."""
        # ---- input validation (no DB touched) ----
        direction = (direction or "").upper()
        if direction not in ("CALL", "PUT"):
            return False, "direction must be CALL or PUT", None
        for n, v in (("entry", entry_price), ("stop", stop_price), ("target", target_price)):
            if not (isinstance(v, (int, float)) and math.isfinite(v) and v > 0):
                return False, f"invalid {n} price", None
        if not (stop_price < entry_price < target_price):
            return False, "need stop < entry < target (premium prices, long option)", None
        try:
            validate_qty(qty, lot_size)
        except ValueError as e:
            return False, str(e), None

        t = self.clock()
        if not self._in_window(t):
            return False, "Outside trading window", None

        # worst case loss = move to stop + round-trip costs
        risk_amount = round((entry_price - stop_price) * qty + option_costs(entry_price, stop_price, qty), 2)
        if risk_amount > self.max_risk_per_trade:
            reason = (f"Risk Rs{risk_amount:.0f} exceeds per-trade limit Rs{self.max_risk_per_trade:.0f} "
                      f"(reduce lots or tighten stop)")
            self._audit("REJECT", reason)
            return False, reason, None

        today = t.strftime("%Y-%m-%d")
        with closing(self._conn()) as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                k = c.execute("SELECT value FROM system_state WHERE key='KILL_SWITCH'").fetchone()
                if k and k["value"] == "ENGAGED":
                    c.execute("ROLLBACK"); self._audit("REJECT", "kill switch")
                    return False, "Kill switch ENGAGED", None

                n_open, open_risk = c.execute(
                    "SELECT COUNT(*), COALESCE(SUM(risk_amount),0) FROM desk_trades WHERE status='OPEN'"
                ).fetchone()
                if n_open >= self.max_open_positions:
                    c.execute("ROLLBACK"); self._audit("REJECT", "max open")
                    return False, f"Max open positions ({n_open}/{self.max_open_positions})", None

                n_today, realized = c.execute(
                    "SELECT COUNT(*), COALESCE(SUM(CASE WHEN status='CLOSED' THEN net_pnl ELSE 0 END),0) "
                    "FROM desk_trades WHERE trade_date=?", (today,)).fetchone()
                if n_today >= self.max_trades_per_day:
                    c.execute("ROLLBACK"); self._audit("REJECT", "max trades")
                    return False, f"Max trades today ({n_today}/{self.max_trades_per_day})", None

                last = [r[0] for r in c.execute(
                    "SELECT net_pnl FROM desk_trades WHERE trade_date=? AND status='CLOSED' "
                    "ORDER BY closed_at DESC, id DESC LIMIT ?", (today, self.max_consecutive_losses))]
                if len(last) == self.max_consecutive_losses and all(x < 0 for x in last):
                    c.execute("ROLLBACK"); self._audit("REJECT", "loss streak")
                    return False, f"{self.max_consecutive_losses} losses in a row - stop for today", None

                projected = round(realized - open_risk - risk_amount, 2)
                if self.max_daily_loss is not None and projected < -self.max_daily_loss:
                    c.execute("ROLLBACK"); self._audit("REJECT", f"daily loss projected {projected}")
                    return False, (f"Worst case day Rs{projected:.0f} would breach daily limit "
                                   f"Rs{self.max_daily_loss:.0f}"), None

                cur = c.execute(
                    "INSERT INTO desk_trades (symbol, direction, entry_price, stop_price, target_price, "
                    "qty, lot_size, risk_amount, status, trade_date, opened_at, signal_note) "
                    "VALUES (?,?,?,?,?,?,?,?, 'OPEN', ?,?,?)",
                    (symbol, direction, entry_price, stop_price, target_price, qty, lot_size,
                     risk_amount, today, t.isoformat(), note[:500]))
                c.execute("COMMIT")
                return True, "OK", cur.lastrowid
            except sqlite3.IntegrityError as e:
                c.execute("ROLLBACK"); return False, f"Rejected by database: {e}", None
            except sqlite3.DatabaseError as e:
                try:
                    c.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                return False, f"Rejected: {e}", None
            except Exception:
                try:
                    c.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def close_trade(self, trade_id: int, exit_price: float, reason: str = "MANUAL") -> Optional[Dict[str, Any]]:
        """Close an OPEN trade. Always allowed (even with kill switch). Returns None if not open."""
        if not (isinstance(exit_price, (int, float)) and math.isfinite(exit_price) and exit_price >= 0):
            raise ValueError("exit_price must be a finite number >= 0")
        t = self.clock()
        with closing(self._conn()) as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                r = c.execute("SELECT entry_price, qty FROM desk_trades WHERE id=? AND status='OPEN'",
                              (trade_id,)).fetchone()
                if not r:
                    c.execute("ROLLBACK"); return None
                res = net_option_pnl(r["entry_price"], float(exit_price), r["qty"])
                c.execute(
                    "UPDATE desk_trades SET status='CLOSED', exit_price=?, gross_pnl=?, costs=?, net_pnl=?, "
                    "close_reason=?, closed_at=? WHERE id=?",
                    (exit_price, res["gross_pnl"], res["costs"], res["net_pnl"], reason[:50],
                     t.isoformat(), trade_id))
                c.execute("COMMIT")
                return {"id": trade_id, **res}
            except Exception:
                try:
                    c.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def set_kill_switch(self, engaged: bool, who: str = "manual") -> None:
        val = "ENGAGED" if engaged else "DISENGAGED"
        with closing(self._conn()) as c:
            c.execute("INSERT OR REPLACE INTO system_state (key, value, updated_at) VALUES ('KILL_SWITCH', ?, ?)",
                      (val, self.clock().isoformat()))
        self._audit("KILL_SWITCH", f"{val} by {who}")

    # ------------------------------------------------------------------ read-only
    def status(self) -> Dict[str, Any]:
        """Advisory snapshot (no write lock). try_open_trade() is the authority."""
        t = self.clock()
        today = t.strftime("%Y-%m-%d")
        with closing(self._conn()) as c:
            k = c.execute("SELECT value, updated_at FROM system_state WHERE key='KILL_SWITCH'").fetchone()
            n_open, open_risk = c.execute(
                "SELECT COUNT(*), COALESCE(SUM(risk_amount),0) FROM desk_trades WHERE status='OPEN'").fetchone()
            stale = c.execute(
                "SELECT COUNT(*) FROM desk_trades WHERE status='OPEN' AND trade_date < ?", (today,)).fetchone()[0]
            n_today, realized = c.execute(
                "SELECT COUNT(*), COALESCE(SUM(CASE WHEN status='CLOSED' THEN net_pnl ELSE 0 END),0) "
                "FROM desk_trades WHERE trade_date=?", (today,)).fetchone()
            last = [r[0] for r in c.execute(
                "SELECT net_pnl FROM desk_trades WHERE trade_date=? AND status='CLOSED' "
                "ORDER BY closed_at DESC, id DESC LIMIT ?", (today, self.max_consecutive_losses))]
        streak = len(last) == self.max_consecutive_losses and all(x < 0 for x in last)
        reasons: List[str] = []
        if k and k["value"] == "ENGAGED":
            reasons.append("Kill switch ENGAGED")
        if not self._in_window(t):
            reasons.append("Outside trading window")
        if n_open >= self.max_open_positions:
            reasons.append("Max open positions")
        if n_today >= self.max_trades_per_day:
            reasons.append("Max trades today")
        if streak:
            reasons.append("Loss streak limit")
        headroom = None
        if self.max_daily_loss is not None:
            headroom = round(self.max_daily_loss + realized - open_risk, 2)
            if headroom <= 0:
                reasons.append("Daily loss limit reached")
        return {
            "allowed": not reasons, "reasons": reasons,
            "kill_switch": k["value"] if k else "DISENGAGED",
            "trades_today": n_today, "open_positions": n_open, "stale_open_positions": stale,
            "realized_pnl_today": round(realized, 2), "open_risk": round(open_risk, 2),
            "daily_loss_headroom": headroom, "max_risk_per_trade": self.max_risk_per_trade,
            "max_daily_loss": self.max_daily_loss, "capital": self.capital,
        }

    def backup(self, keep: int = 7) -> str:
        """Online-safe copy of the DB into DATA_DIR/backups. Call daily after market close.
        NOTE: a backup on the same volume does not protect against volume loss - also
        download one copy off-platform weekly."""
        bdir = os.path.join(os.path.dirname(self.db_path) or ".", "backups")
        os.makedirs(bdir, exist_ok=True)
        dest = os.path.join(bdir, f"nova_risk_{self.clock().strftime('%Y%m%d_%H%M%S')}.db")
        with closing(self._conn()) as src, closing(sqlite3.connect(dest)) as dst:
            src.backup(dst)
        files = sorted(f for f in os.listdir(bdir) if f.startswith("nova_risk_"))
        for f in files[:-keep]:
            os.remove(os.path.join(bdir, f))
        return dest

    def closed_net_pnls(self) -> List[float]:
        """All closed-trade net P&Ls in order - feed this to edge.summarize()."""
        with closing(self._conn()) as c:
            return [r[0] for r in c.execute(
                "SELECT net_pnl FROM desk_trades WHERE status='CLOSED' ORDER BY closed_at, id")]
