"""US hunt runner pre-filter + liquidity/spread filter + universe coverage (Brent 2026-12-09, PAPER). No network.
Runners = liquid names moving >= 4% on >= 2x volume. They used to be invisible because the US plan only analysed the top
CAND_N (40) rows by trend rank_score. Thin names (quoted spread 2.2%) used to pass because nothing measured spread."""
import os, sys, json, csv, math, random, tempfile, types, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import hunt_orchestrator as HO, us_runner_filter as RF

def bars_flat(px, n=260): return [dict(h=px * 1.01, l=px * 0.99, c=px)] * n
def bars_walk(n=260, vol=0.02, spread=0.0005, seed=1, last_move=None):
    random.seed(seed); p = 100.0; out = []
    for _ in range(n):
        h = l = p
        for _ in range(26):
            p *= math.exp(random.gauss(0, vol / math.sqrt(26))); h = max(h, p); l = min(l, p)
        c = p * (1 + random.choice((-1, 1)) * spread / 2)
        out.append(dict(h=h * (1 + spread / 2), l=l * (1 - spread / 2), c=c))
    if last_move is not None:
        pc = out[-2]["c"]; c = pc * (1 + last_move / 100); out[-1] = dict(h=max(c, pc) * 1.005, l=min(c, pc) * 0.995, c=c)
    return out
COLS = ["sym", "venue", "dir", "px", "atr", "atr_pct", "lo10", "pdl", "hi20", "pdh", "rsi", "roc5", "relvol", "adv_usd", "rank_score",
        "sector", "excluded", "country", "earn_days", "gap_pct", "float_sh", "spread_bp"]
def row(sym, d="long", score=1.0, sector=None, **kw):
    r = dict(sym=sym, venue="ibkr", dir=d, px="100", atr="2", atr_pct="2", lo10="99", pdl="99.5", hi20="101", pdh="100.5", rsi="50", roc5="0",
             relvol="1", adv_usd="5e8", rank_score=str(score), sector=sector or "S_" + sym, excluded="", country="United States", earn_days="",
             gap_pct="", float_sh="", spread_bp="")
    r.update({k: str(v) for k, v in kw.items()}); return r


class Spread(unittest.TestCase):
    def test_estimate_undefined_on_flat_or_short_tape(self):
        self.assertIsNone(RF.hl_spread_est_pct(bars_flat(100)))
        self.assertIsNone(RF.hl_spread_est_pct(bars_walk(n=10)))
    def test_estimate_separates_thin_from_liquid(self):
        liquid = RF.hl_spread_est_pct(bars_walk(vol=0.02, spread=0.0005)); thin = RF.hl_spread_est_pct(bars_walk(vol=0.02, spread=0.04))
        self.assertLess(liquid, RF.EST_MAX_SPREAD_PCT); self.assertGreater(thin, RF.EST_MAX_SPREAD_PCT)
    def test_source_priority_scan_then_quote_then_estimate(self):
        b = bars_walk()
        self.assertEqual(RF.spread_pct(dict(sym="A", spread_bp="30"), b, lambda s: 999)[:3], (0.3, "scan spread_bp", True))
        self.assertEqual(RF.spread_pct(dict(sym="A"), b, lambda s: 12.0)[:3], (0.12, "live bid/ask", True))
        sp, src, q = RF.spread_pct(dict(sym="A"), b, lambda s: None); self.assertEqual((src, q), ("daily high-low estimate", False))
        self.assertEqual(RF.spread_pct(dict(sym="A"), bars_flat(100), None), (None, "unknown", False))
    def test_liquidity_block_cuts_thin_quoted_name(self):
        self.assertTrue(RF.liquidity_block(dict(sym="GLOO"), None, quote_fn=lambda s: 220.0)[0].startswith("liquidity: spread 2.20% > 1.00%"))
        self.assertEqual(RF.liquidity_block(dict(sym="LULU"), None, quote_fn=lambda s: 4.0), [])
        self.assertEqual(RF.liquidity_block(dict(sym="UNK"), bars_flat(100)), [])                 # unknown passes (open gate re-checks)
        self.assertTrue(RF.liquidity_block(dict(sym="THIN"), bars_walk(spread=0.04)))            # estimate-only, clearly thin
        self.assertEqual(RF.liquidity_block(dict(sym="VOL"), bars_walk(vol=0.04, spread=0.0005)), [])   # volatile but liquid: not cut on estimate


class Runner(unittest.TestCase):
    S = RF.settings({})
    def test_settings_override(self):
        s = RF.settings(dict(runner_prefilter=dict(min_relvol=3, junk=1))); self.assertEqual(s["min_relvol"], 3); self.assertNotIn("junk", s)
    def test_row_prepass(self):
        ok = row("R", relvol=3, gap_pct=6)
        self.assertEqual(RF.row_prepass(ok, self.S), (True, None))
        self.assertFalse(RF.row_prepass(dict(ok, relvol="1.5"), self.S)[0])
        self.assertFalse(RF.row_prepass(dict(ok, adv_usd="1e7"), self.S)[0])
        self.assertFalse(RF.row_prepass(dict(ok, px="3"), self.S)[0])
        self.assertFalse(RF.row_prepass(dict(ok, float_sh="2e6"), self.S)[0])
        self.assertTrue(RF.row_prepass(dict(ok, float_sh="4e7"), self.S)[0])
        self.assertFalse(RF.row_prepass(dict(ok, gap_pct="2"), self.S)[0])
        self.assertTrue(RF.row_prepass(dict(ok, gap_pct="", roc5="7"), self.S)[0])   # no gap column: 5d move stands in for the pre-pass
        self.assertFalse(RF.row_prepass(dict(ok, venue="kraken"), self.S)[0])
    def test_promotes_aligned_tight_liquid_movers_best_first(self):
        rows = [row("BIG", relvol=8, gap_pct=12), row("MID", relvol=3, gap_pct=5), row("WRONGWAY", relvol=5, gap_pct=-7),
                row("SHORTR", d="short", relvol=4, gap_pct=-6), row("WIDE", relvol=6, gap_pct=9), row("QUIET", relvol=1, gap_pct=9)]
        q = dict(WIDE=150.0).get
        got, lg = RF.runner_rows(rows, lambda s: bars_walk(), self.S, quote_fn=lambda s: q(s, 5.0))
        self.assertEqual([r["sym"] for r, _ in got], ["BIG", "SHORTR", "MID"])
        cut = {c["ticker"]: c["reason"] for c in lg["bars_cut"]}
        self.assertIn("long direction", cut["WRONGWAY"]); self.assertIn("too wide", cut["WIDE"])
        self.assertEqual(lg["row_rejects"].get("relvol < 2"), 1)
    def test_move_from_bars_when_no_gap_column(self):
        r = row("R", relvol=3, roc5=8)
        got, _ = RF.runner_rows([r], lambda s: bars_walk(last_move=7.0), self.S, quote_fn=lambda s: 5.0)
        self.assertEqual(got[0][1]["move_src"], "last session close/close"); self.assertAlmostEqual(got[0][1]["move_pct"], 7.0, places=1)
    def test_caps_and_exclude(self):
        rows = [row("R%d" % i, relvol=3 + i, gap_pct=6) for i in range(15)]
        got, _ = RF.runner_rows(rows, lambda s: bars_walk(), self.S, exclude={"R14"}, quote_fn=lambda s: 5.0)
        self.assertEqual(len(got), self.S["max_promote"]); self.assertNotIn("R14", [r["sym"] for r, _ in got])
    def test_runner_score_order(self):
        a = RF.runner_score(dict(move_pct=12, relvol=8, float_sh=2e7)); b = RF.runner_score(dict(move_pct=5, relvol=2.5, float_sh=5e8))
        self.assertGreater(a, b); self.assertTrue(0 <= b <= a <= 1)


class Plan(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.saved = {k: getattr(HO, k) for k in ("BASE", "ORCH", "PLAN_DIR", "STATUS", "EVENTS")}
        HO.BASE = self.d; HO.ORCH = os.path.join(self.d, "state", "hunt_orch"); HO.EVENTS = os.path.join(HO.ORCH, "events.jsonl")
        os.makedirs(os.path.join(self.d, "state", "calendar", "inputs")); os.makedirs(os.path.join(self.d, "state", "hunt48_short"))
        os.makedirs(HO.ORCH, exist_ok=True)
    def tearDown(self):
        for k, v in self.saved.items(): setattr(HO, k, v)
    def build(self, rows, quotes=None, conf=None):
        with open(os.path.join(self.d, "state", "calendar", "inputs", "ranked.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLS); w.writeheader(); [w.writerow(r) for r in rows]
        json.dump(dict(trades=[]), open(os.path.join(self.d, "state", "hunt48_short", "ledger.json"), "w"))
        if conf is not None: json.dump(conf, open(os.path.join(HO.ORCH, "config.json"), "w"))
        log = []
        P, an = HO.us_build_plan("20261209", 0.66, log, bars_fn=lambda s: bars_flat(100), sector_of=lambda tk, t=None: "S_" + tk,
                                 quote_fn=(lambda s: (quotes or {}).get(s)))
        return P, an, log, json.load(open(os.path.join(HO.ORCH, "us_scan", "20261209", "candidates.json")))
    def trend_rows(self, n=45): return [row("T%02d" % i, score=50 - i) for i in range(n)]
    def test_runner_deep_in_list_reaches_the_plan(self):
        rows = self.trend_rows() + [row("RUNR", score=-5, relvol=4, gap_pct=8, roc5=8, float_sh=6e7)]
        P, an, log, C = self.build(rows, quotes=dict(RUNR=6.0))
        self.assertIn("RUNR", an); self.assertEqual(C["runners"], ["RUNR"])
        self.assertIn("RUNR", [s["ticker"] for s in P["set"]] + [c["ticker"] for c in C["cands"]])
        c = an["RUNR"]; self.assertGreater(c["runner_bonus"], 0); self.assertLessEqual(c["runner_bonus"], RF.DEFAULTS["bonus_max"])
        st = next(x for x in log if x["step"] == "runner_prefilter"); self.assertEqual(st["added_to_pool"], ["RUNR"])
    def test_without_prefilter_runner_never_analysed(self):
        rows = self.trend_rows() + [row("RUNR", score=-5, relvol=4, gap_pct=8, roc5=8)]
        P, an, log, C = self.build(rows, quotes=dict(RUNR=6.0), conf=dict(runner_prefilter=dict(enabled=False)))
        self.assertNotIn("RUNR", an); self.assertEqual(C["runners"], [])
    def test_runner_still_faces_desk_gates(self):
        rows = self.trend_rows() + [row("PUMP", score=-5, relvol=5, gap_pct=9, roc5=12)]   # quick_screen pump-chase (5d>10% on >3x vol)
        P, an, log, C = self.build(rows, quotes=dict(PUMP=6.0))
        self.assertNotIn("PUMP", an)
        st = next(x for x in log if x["step"] == "runner_prefilter"); self.assertIn("pump-chase", st["gate_cut"][0]["reason"])
    def test_thin_spread_name_cut_from_plan(self):
        rows = [row("GLOO", score=9), row("LULU", score=8)]
        P, an, log, C = self.build(rows, quotes=dict(GLOO=220.0, LULU=4.0))
        self.assertNotIn("GLOO", an); self.assertIn("LULU", an)
        self.assertTrue(any(x["ticker"] == "GLOO" and x["reason"].startswith("liquidity: spread 2.20%") for x in C["cut"]))
        self.assertEqual((an["LULU"]["spread_est_pct"], an["LULU"]["spread_src"]), (0.04, "live bid/ask"))
    def test_spread_cap_configurable(self):
        P, an, log, C = self.build([row("GLOO", score=9)], quotes=dict(GLOO=220.0), conf=dict(us_max_spread_pct=3.0))
        self.assertIn("GLOO", an)


class Coverage(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(); self.saved = {k: getattr(HO, k) for k in ("BASE", "ORCH")}
        HO.BASE = self.d; HO.ORCH = os.path.join(self.d, "state", "hunt_orch")
        os.makedirs(os.path.join(HO.ORCH, "us_scan", "D")); os.makedirs(os.path.join(self.d, "state", "calendar", "inputs"))
    def tearDown(self):
        for k, v in self.saved.items(): setattr(HO, k, v)
    def put(self, listed, liquid, scored):
        json.dump(dict(universe=dict(us_listed=listed, us_liquid=liquid), feeds={"nasdaqtrader:otherlisted.txt": dict(ok=True)}),
                  open(os.path.join(HO.ORCH, "us_scan", "D", "scan_report.json"), "w"))
        with open(os.path.join(self.d, "state", "calendar", "inputs", "ranked_all_incl_excluded.csv"), "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["sym", "venue"]); w.writeheader(); [w.writerow(dict(sym="S%d" % i, venue="ibkr")) for i in range(scored)]
    def test_full_universe_ok(self):
        self.put(8100, 3900, 3800); c = HO.us_coverage("D", [])
        self.assertTrue(c["ok"]); self.assertEqual((c["us_listed"], c["us_scored"]), (8100, 3800)); self.assertIn("nasdaqtrader:otherlisted.txt", c["feeds"])
    def test_short_listed_universe_flagged(self):
        self.put(5200, 3000, 2950); c = HO.us_coverage("D"); self.assertFalse(c["ok"]); self.assertIn("5200 < 7000", c["why"][0])
    def test_lost_ohlcv_chunks_flagged(self):
        self.put(8100, 3900, 2700); c = HO.us_coverage("D"); self.assertFalse(c["ok"]); self.assertIn("2700 of 3900", c["why"][0])
    def test_missing_report_flagged(self):
        self.assertFalse(HO.us_coverage("D")["ok"])


class IdeaScreenUniverse(unittest.TestCase):
    def test_other_listed_parsed(self):
        sys.modules.setdefault("yfinance", types.ModuleType("yfinance"))
        import importlib; sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "idea_feeds"))
        S = importlib.import_module("us_universe_screen")
        txt = ("ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
               "JILL|J.Jill, Inc. Common Stock|N|JILL|N|100|N|JILL\n"
               "LULU|lululemon athletica inc. Common Stock|N|LULU|N|100|N|LULU\n"
               "SPY|SPDR S&P 500 ETF Trust|P|SPY|Y|100|N|SPY\n"
               "ABC.WS|ABC Corp Warrants|N|ABC.WS|N|100|N|ABC.WS\n"
               "ZTST|Test Common Stock|N|ZTST|N|100|Y|ZTST\n"
               "BRK.B|Berkshire Hathaway Class B Common Stock|N|BRK.B|N|100|N|BRK.B\n"
               "File Creation Time: 1209202600:00|||||||\n")
        syms, raw = S.parse_other_listed(txt)
        self.assertEqual(syms, ["JILL", "LULU"]); self.assertEqual(raw, 6)


if __name__ == "__main__": unittest.main()
