import math, os, shutil, sqlite3, tempfile, threading, unittest
from datetime import datetime, timedelta, timezone
from costs import option_costs, net_option_pnl, breakeven_exit, validate_qty
from risk import RiskGuard, IST
from bias import calculate_confluence_bias, init_shadow, log_shadow
from edge import summarize, wilson_interval

# Tuesday 2026-10-06 11:00 IST (inside window)
MKT = datetime(2026, 10, 6, 11, 0, tzinfo=IST)


def mk(tmp, **kw):
    clock = kw.pop("clock", lambda: MKT)
    g = RiskGuard(capital=kw.pop("capital", 200000), db_path=os.path.join(tmp, "t.db"),
                  clock=clock, **kw)
    g.init_schema()
    return g


def trade(g, entry=100.0, stop=70.0, target=140.0, qty=65, lot=65):
    return g.try_open_trade("NIFTY", "CALL", entry, stop, target, qty, lot)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestCosts(Base):
    def test_hand_computed(self):
        self.assertAlmostEqual(option_costs(100, 120, 65), 130.02, places=2)
        r = net_option_pnl(100, 120, 65)
        self.assertEqual(r["gross_pnl"], 1300.0)
        self.assertAlmostEqual(r["net_pnl"], 1169.98, places=2)
    def test_worthless_expiry(self):
        self.assertGreater(option_costs(50, 0, 65), 0)
    def test_bad_inputs(self):
        for a in [(0, 1, 65), (-1, 1, 65), (float("nan"), 1, 65), (1, -1, 65), (1, 1, 0)]:
            with self.assertRaises(ValueError):
                option_costs(*a)
    def test_lot_validation(self):
        validate_qty(130, 65)
        with self.assertRaises(ValueError): validate_qty(100, 65)
        with self.assertRaises(ValueError): validate_qty(0, 65)
    def test_breakeven_consistent(self):
        be = breakeven_exit(100, 65)
        self.assertGreater(be, 100)
        self.assertAlmostEqual(net_option_pnl(100, be, 65)["net_pnl"], 0.0, delta=0.05)


class TestRisk(Base):
    def test_open_and_close_pnl(self):
        g = mk(self.tmp)
        ok, why, tid = trade(g)
        self.assertTrue(ok, why)
        res = g.close_trade(tid, 120.0, "TARGET")
        self.assertAlmostEqual(res["net_pnl"], 1169.98, places=2)
        self.assertIsNone(g.close_trade(tid, 120.0))          # double close impossible
        self.assertEqual(g.closed_net_pnls(), [1169.98])

    def test_race_max_trades_exactly(self):
        g = mk(self.tmp, max_trades_per_day=6, max_open_positions=50, capital=10_000_000)
        out = []
        def w(): out.append(trade(g)[0])
        ts = [threading.Thread(target=w) for _ in range(30)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(sum(out), 6)

    def test_race_single_open_position(self):
        g = mk(self.tmp, max_open_positions=1, max_trades_per_day=50, capital=10_000_000)
        out = []
        def w(): out.append(trade(g)[0])
        ts = [threading.Thread(target=w) for _ in range(30)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(sum(out), 1)

    def test_kill_switch_blocks_but_exit_allowed(self):
        g = mk(self.tmp)
        ok, _, tid = trade(g); self.assertTrue(ok)
        g.set_kill_switch(True)
        self.assertFalse(trade(g)[0])
        self.assertIsNotNone(g.close_trade(tid, 90.0))        # can always exit
        g.set_kill_switch(False)
        self.assertTrue(trade(g)[0])

    def test_trigger_blocks_raw_insert(self):
        g = mk(self.tmp); g.set_kill_switch(True)
        c = sqlite3.connect(g.db_path)
        with self.assertRaises(sqlite3.DatabaseError):
            c.execute("INSERT INTO desk_trades (symbol,direction,entry_price,stop_price,target_price,qty,"
                      "lot_size,risk_amount,trade_date,opened_at) VALUES ('N','CALL',1,0.5,2,65,65,1,'x','x')")
        c.close()

    def test_per_trade_risk_limit(self):
        g = mk(self.tmp, capital=100000)                       # limit Rs1500
        ok, why, _ = trade(g)                                  # 30*65=1950+costs > 1500
        self.assertFalse(ok); self.assertIn("per-trade", why)
        self.assertTrue(trade(g, entry=100, stop=85, target=130)[0])  # 15*65=975+costs

    def test_daily_loss_and_streak(self):
        g = mk(self.tmp, capital=200000, max_trades_per_day=10, max_consecutive_losses=3)
        for _ in range(3):
            ok, why, tid = trade(g, entry=100, stop=90, target=130); self.assertTrue(ok, why)
            g.close_trade(tid, 90.0, "SL")
        ok, why, _ = trade(g, entry=100, stop=90, target=130)
        self.assertFalse(ok); self.assertIn("in a row", why)

    def test_daily_loss_limit_projection(self):
        g = mk(self.tmp, capital=100000, max_risk_per_trade_pct=1.5, max_daily_loss_pct=3.0,
               max_trades_per_day=10, max_consecutive_losses=10)
        res = []
        for _ in range(4):
            ok, why, tid = trade(g, entry=100, stop=85, target=130)
            res.append(ok)
            if ok: g.close_trade(tid, 85.0, "SL")
        self.assertEqual(res[:2], [True, True])
        self.assertFalse(all(res))                             # limit eventually stops trading

    def test_bad_inputs_rejected(self):
        g = mk(self.tmp)
        self.assertFalse(g.try_open_trade("N", "BUY", 100, 70, 140, 65, 65)[0])
        self.assertFalse(g.try_open_trade("N", "CALL", 100, 110, 140, 65, 65)[0])   # stop > entry
        self.assertFalse(g.try_open_trade("N", "CALL", 100, 70, 90, 65, 65)[0])     # target < entry
        self.assertFalse(g.try_open_trade("N", "CALL", 100, 70, 140, 100, 65)[0])   # qty not lot multiple
        self.assertFalse(g.try_open_trade("N", "CALL", float("nan"), 70, 140, 65, 65)[0])

    def test_window_and_weekend(self):
        late = lambda: datetime(2026, 10, 6, 15, 30, tzinfo=IST)
        sat = lambda: datetime(2026, 10, 10, 11, 0, tzinfo=IST)
        self.assertFalse(trade(mk(self.tmp, clock=late))[0])
        self.assertFalse(trade(mk(self.tmp, clock=sat))[0])

    def test_status_is_read_only_and_correct(self):
        g = mk(self.tmp)
        s = g.status(); self.assertTrue(s["allowed"]); self.assertEqual(s["trades_today"], 0)
        _, _, tid = trade(g)
        s = g.status(); self.assertEqual(s["open_positions"], 1); self.assertFalse(s["allowed"])
        # a writer holding the lock must not block status()
        c = sqlite3.connect(g.db_path, isolation_level=None); c.execute("BEGIN IMMEDIATE")
        try: g.status()
        finally: c.execute("ROLLBACK"); c.close()

    def test_persistence_across_restart(self):
        g = mk(self.tmp); g.set_kill_switch(True)
        g2 = RiskGuard(capital=200000, db_path=g.db_path, clock=lambda: MKT); g2.init_schema()
        self.assertEqual(g2.status()["kill_switch"], "ENGAGED")

    def test_backup_prunes(self):
        g = mk(self.tmp); trade(g)
        for i in range(10):
            g.clock = (lambda i=i: MKT + timedelta(seconds=i)); g.backup(keep=3)
        bdir = os.path.join(self.tmp, "backups")
        self.assertEqual(len(os.listdir(bdir)), 3)
        c = sqlite3.connect(os.path.join(bdir, sorted(os.listdir(bdir))[-1]))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM desk_trades").fetchone()[0], 1); c.close()

    def test_config_validation(self):
        for kw in [dict(capital=0), dict(capital=float("nan")), dict(capital=1e5, max_risk_per_trade_pct=0),
                   dict(capital=1e5, max_daily_loss_pct=1, max_risk_per_trade_pct=2),
                   dict(capital=1e5, max_trades_per_day=0)]:
            with self.assertRaises(ValueError): RiskGuard(**kw)


class TestBias(Base):
    def test_bounds_and_none(self):
        s, _ = calculate_confluence_bias(10.0, 0.5, -9e9, 9e9)
        self.assertLessEqual(s, 3.0); self.assertGreaterEqual(s, -3.0)
        s2, _ = calculate_confluence_bias(0.0); self.assertEqual(s2, 0.0)
    def test_signs(self):
        a, _ = calculate_confluence_bias(1.0, delta_call_oi=0, delta_put_oi=1_000_000)
        b, _ = calculate_confluence_bias(1.0, delta_call_oi=1_000_000, delta_put_oi=0)
        self.assertGreater(a, b)
    def test_expiry_damps_derivatives_only(self):
        n, _ = calculate_confluence_bias(1.0, pcr=0.5)
        e, _ = calculate_confluence_bias(1.0, pcr=0.5, is_expiry_day=True)
        base, _ = calculate_confluence_bias(1.0)
        self.assertLess(abs(e - base), abs(n - base))
    def test_nan_handling(self):
        with self.assertRaises(ValueError): calculate_confluence_bias(float("nan"))
        s, note = calculate_confluence_bias(1.0, pcr=float("nan"), delta_call_oi=float("nan"), delta_put_oi=1.0)
        self.assertIn("invalid", note); self.assertTrue(math.isfinite(s))
    def test_shadow_log(self):
        p = os.path.join(self.tmp, "s.db"); init_shadow(p)
        only, conf = log_shadow(p, MKT.isoformat(), "NIFTY", 24500.0, 1.0, pcr=0.6)
        c = sqlite3.connect(p); n = c.execute("SELECT COUNT(*) FROM shadow_scores").fetchone()[0]; c.close()
        self.assertEqual(n, 1); self.assertNotEqual(only, conf)


class TestEdge(unittest.TestCase):
    def test_empty_and_small(self):
        self.assertIn("INSUFFICIENT", summarize([])["verdict"])
        self.assertIn("INSUFFICIENT", summarize([100.0] * 50)["verdict"])
    def test_no_edge(self):
        x = [-50.0, 40.0] * 100
        self.assertIn("NO_EDGE", summarize(x)["verdict"])
    def test_validated_needs_ci_above_zero(self):
        x = [300.0, -100.0, 250.0, -120.0] * 60                  # clearly positive, n=240
        s = summarize(x); self.assertIn("VALIDATED", s["verdict"]); self.assertGreater(s["expectancy_95ci"][0], 0)
    def test_noisy_positive_is_not_validated(self):
        x = ([500.0] * 51 + [-480.0] * 49) * 2                   # tiny positive mean, huge variance
        self.assertNotIn("VALIDATED", summarize(x)["verdict"])
    def test_known_numbers(self):
        s = summarize([100.0, -50.0, 100.0, -50.0])
        self.assertEqual(s["expectancy_per_trade"], 25.0); self.assertEqual(s["profit_factor"], 2.0)
        self.assertEqual(s["max_drawdown"], 50.0)
        lo, hi = wilson_interval(55, 100); self.assertAlmostEqual(lo, 0.4524, places=3)
        self.assertLess(lo, 0.5)                                 # 55/100 is NOT proof of >50%
    def test_nan_filtered(self):
        self.assertEqual(summarize([1.0, float("nan"), 2.0])["n"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=1)
