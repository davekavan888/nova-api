import os, shutil, tempfile, threading, unittest
from vault import Vault
import ask

def mk_day(date, o, hl_pairs):
    """3 ORB candles then more candles; returns Angel-style rows."""
    rows = []
    times = ["09:15","09:20","09:25","09:30","09:35","09:40","15:25"]
    price = o
    for t, (h, l, c) in zip(times, hl_pairs):
        rows.append([f"{date}T{t}:00+05:30", price, h, l, c, 0]); price = c
    return rows

class T(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(); self.v = Vault(os.path.join(self.tmp, "v.db")); self.v.init()
    def tearDown(self): shutil.rmtree(self.tmp, ignore_errors=True)

    def load_two_days(self):
        # day1: opens 100, closes 101
        self.v.upsert_candles("NIFTY", mk_day("2026-10-05", 100, [(101,99,100),(101,99.5,100.5),(101,99.8,100.2),(100.6,100,100.3),(100.8,100.1,100.5),(101,100.4,100.9),(101.2,100.8,101)]))
        # day2: gap up to 103, ORB 102.5-103.5, then breaks up and holds, closes 105
        self.v.upsert_candles("NIFTY", mk_day("2026-10-06", 103, [(103.5,102.8,103.2),(103.4,102.5,103.0),(103.5,102.9,103.3),(104,103.2,103.9),(104.5,103.8,104.4),(105,104.3,104.9),(105.2,104.7,105)]))

    def test_upsert_idempotent_and_clean(self):
        rows = mk_day("2026-10-05", 100, [(101,99,100)]*7)
        self.assertEqual(self.v.upsert_candles("NIFTY", rows), 7)
        self.v.upsert_candles("NIFTY", rows)
        self.assertEqual(len(self.v.day_candles("NIFTY", "2026-10-05")), 7)
        bad = [["x", "a", 1, 1, 1], ["2026-10-05T10:00:00+05:30", 100, 99, 101, 100], ["2026-10-05T10:05:00+05:30", float("nan"), 1, 1, 1]]
        self.assertEqual(self.v.upsert_candles("NIFTY", bad), 0)

    def test_day_summary_known_numbers(self):
        self.load_two_days()
        s = self.v.day_summary("NIFTY", "2026-10-06")
        self.assertAlmostEqual(s["gap_pct"], (103-101)/101*100, places=2)
        self.assertEqual(s["orb_break"], "UP"); self.assertTrue(s["orb_break_held"])
        self.assertEqual(s["orb_high"], 103.5); self.assertEqual(s["orb_low"], 102.5)
        self.assertAlmostEqual(s["ret_pct"], (105-103)/103*100, places=2)
        self.assertIsNone(self.v.day_summary("NIFTY", "2026-01-01"))

    def test_orb_stats_honest_note(self):
        self.load_two_days()
        st = self.v.orb_stats("NIFTY")
        self.assertEqual(st["days"], 2); self.assertEqual(st["up_breaks"], 1)
        self.assertIn("too short", st["note"])

    def test_flows_csv_variants_and_errors(self):
        csv1 = "Category,Date,Buy Value(Rs Crores),Sell Value(Rs Crores),Net Value(Rs Crores)\nDII,06-Oct-2026,\"12,000.50\",10000.25,2000.25\nFII/FPI,06-Oct-2026,9000,11500.5,-2500.5\n"
        r = self.v.import_fii_dii_csv(csv1)
        self.assertEqual(r["imported"], 1)
        f = self.v.recent_flows("2026-10-06", 1)[0]
        self.assertEqual(f["fii_net"], -2500.5); self.assertEqual(f["dii_net"], 2000.25); self.assertEqual(f["dii_buy"], 12000.5)
        self.v.import_fii_dii_csv(csv1)            # re-import = no duplicates
        self.assertEqual(len(self.v.recent_flows("2026-10-06", 10)), 1)
        bad = self.v.import_fii_dii_csv("foo,bar\n1,2\n")
        self.assertEqual(bad["imported"], 0); self.assertTrue(bad["errors"])
        half = self.v.import_fii_dii_csv("Category,Date,Net\nFII,07-Oct-2026,5\n")
        self.assertEqual(half["imported"], 0)       # needs both rows - never guesses
        with self.assertRaises(ValueError): self.v.add_flows("notadate", 1, 1)

    def test_event_risk(self):
        self.assertEqual(self.v.event_risk("2026-10-06")["level"], 0)
        self.v.add_event("2026-10-07", "RBI policy", "high")
        r = self.v.event_risk("2026-10-06", 2)
        self.assertEqual(r["level"], 3); self.assertIn("stand aside", r["advice"])
        self.assertEqual(self.v.event_risk("2026-10-09", 2)["level"], 0)

    def test_similar_days_warns_on_short_history(self):
        self.load_two_days()
        sim = self.v.similar_days("NIFTY", "2026-10-06")
        self.assertIn("anecdotes", sim["warning"])
        self.assertEqual(len(sim["neighbors"]), 0)    # only 1 earlier day, and it has no previous-day move

    def test_context_has_facts_and_caveats(self):
        self.load_two_days(); self.v.add_event("2026-10-07", "US CPI", "medium")
        self.v.add_flows("2026-10-06", -2500, 2000)
        ctx = self.v.build_ai_context("NIFTY", "2026-10-06", {"signal": "CALL", "session": "MOMENTUM"})
        for needle in ("signal=CALL", "FII -2500", "lagging", "US CPI", "ORB HISTORY", "too short"):
            self.assertIn(needle, ctx)
        self.assertNotIn("nan", ctx.lower())

    def test_quota_atomic(self):
        out = []
        def w(): out.append(self.v.use_ai_quota("2026-10-06", 5))
        ts = [threading.Thread(target=w) for _ in range(20)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(sum(out), 5)

    def test_request_shape_and_guards(self):
        req = ask.build_request("  why is it WAIT?  ", "ctx")
        self.assertEqual(req["model"], "claude-haiku-5-5"); self.assertLessEqual(req["max_tokens"], 500)
        self.assertIn("cannot predict", req["system"]); self.assertIn("why is it WAIT?", req["messages"][0]["content"])
        with self.assertRaises(ValueError): ask.clean_question("   ")
        self.assertEqual(len(ask.clean_question("x" * 5000)), ask.MAX_QUESTION_CHARS)

    def test_cap_blocks_before_api_call(self):
        self.v.use_ai_quota("2026-10-06", 1)
        self.assertIn("limit", ask.ask(self.v, "NIFTY", "2026-10-06", "hi", cap=1))   # no API call, no key needed

if __name__ == "__main__":
    unittest.main(verbosity=1)
