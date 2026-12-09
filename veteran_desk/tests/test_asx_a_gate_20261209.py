"""asx_a_gate_20261209 (Brent): ASX A-grade at half size only after a week of results. Gate defaults OFF; A+ full size; ASX long-only;
rejected A-grade signals logged for asx_a_report. PAPER."""
import datetime as dt, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
import pytest
import funder_gate as FG
from veteran_desk import book as BK, asx_grade_gate as AG, asx_a_report as AR

U = dt.timezone.utc; T = dt.datetime(2026, 12, 9, 1, 0, tzinfo=U)   # Wed 12:00 Sydney - ASX open
ON = dict(asx_a_grade_half_size=True, size_fraction=0.5)


# ---- config ----
def test_repo_config_defaults_off():
    cfg = AG.load_config()
    assert cfg["asx_a_grade_half_size"] is False and cfg["size_fraction"] == 0.5
def test_missing_or_bad_config_fails_closed(tmp_path):
    assert AG.load_config(str(tmp_path / "nope.json"))["asx_a_grade_half_size"] is False
    p = tmp_path / "c.json"; p.write_text("{not json"); assert AG.load_config(str(p))["asx_a_grade_half_size"] is False
    p.write_text(json.dumps({"asx_a_grade_half_size": "yes"})); assert AG.load_config(str(p))["asx_a_grade_half_size"] is False   # only real true
def test_fraction_never_above_half(tmp_path):
    p = tmp_path / "c.json"; p.write_text(json.dumps({"asx_a_grade_half_size": True, "size_fraction": 1.0}))
    assert AG.load_config(str(p)) == ON


# ---- decision ----
def test_decide_matrix():
    off = dict(asx_a_grade_half_size=False, size_fraction=0.5)
    assert AG.decide("LONG", "A+", "ASX", off)["action"] == "pass"
    assert AG.decide("LONG", "A", "US", off)["action"] == "pass"
    d = AG.decide("LONG", "A", "ASX", off); assert d["action"] == "reject" and d["reason"].startswith(AG.REASON_OFF) and d["shadow"]
    d = AG.decide("LONG", "A", "ASX", ON); assert d["action"] == "half" and d["fraction"] == 0.5
    for cfg in (off, ON):
        d = AG.decide("SHORT", "A", "ASX", cfg); assert d["action"] == "reject" and d["reason"].startswith(AG.REASON_SHORT) and not d["shadow"]
# ---- book arm path (fresh tmp book) ----
@pytest.fixture
def run(tmp_path, monkeypatch):
    shadow = tmp_path / "shadow.jsonl"
    monkeypatch.setattr(AG, "shadow_path", lambda *a, **k: str(shadow))
    def _run(grade, side="LONG", ticker="BHP.AX", cfg=None, eid="VET-ASX-1", stop=None):
        if cfg is not None: monkeypatch.setattr(AG, "load_config", lambda path=None: dict(cfg))
        book, q = str(tmp_path / ("b_%s.json" % eid)), str(tmp_path / ("q_%s.json" % eid))
        stop, target = (40.0, 55.0) if side == "LONG" else (50.0, 35.0)   # wide stop: A+ 4% fits under the 40% seat notional cap
        e = dict(id=eid, book="veteran", state=FG.WAIT, decision="approve", ticker=ticker, side=side, entry=45.0, stop=stop, target=target,
                 gate_size_mult=1.0, grade=grade, tags={"strategy": "veteran:price_action grade %s" % grade})
        if stop is not None: e["stop"] = stop
        json.dump({"entries": {eid: e}}, open(q, "w"))
        for k, v in dict(BOOK=book, now=lambda: T, fallback_quote=lambda s: None, ATR_FN=lambda s: 0.5, NEWS_FN=lambda p: None,
                         BARS_FN=lambda s, c: None, firm_ok=lambda: (True, ""), posture=lambda: (False, "risk-off")).items():
            monkeypatch.setattr(BK, k, v)
        D = BK.tick(price_fn=lambda s: dict(last=45.2, hi=45.3, lo=45.1, open=45.2, asof=T.isoformat()), au=0.65, queue_path=q)
        ev = {x[0]: tuple(x) for x in D["last_events"]}.get(eid)
        return D["seats"]["price_action"]["positions"].get(eid), ev, AR.load_shadow(str(shadow))
    return _run

def test_default_off_rejects_asx_A_and_logs_shadow(run):
    p, ev, sh = run("A")
    assert p is None and ev[1] == "blocked" and ev[2].startswith(AG.REASON_OFF)
    assert len(sh) == 1 and sh[0]["ticker"] == "BHP.AX" and sh[0]["entry"] == 45.0 and sh[0]["mode"] == "paper"
def test_aplus_full_size_unchanged(run):
    p, ev, sh = run("A+")
    assert p is not None and p["risk_pct"] == BK.RISK_A_PLUS and not p.get("asx_a_half") and sh == []
    p2, _, _ = run("A+", cfg=ON, eid="VET-ASX-2"); assert p2["risk_pct"] == BK.RISK_A_PLUS and p2["shares"] == p["shares"]
def test_gate_on_arms_A_at_half_of_aplus(run):
    full, _, _ = run("A+", cfg=ON, eid="VET-ASX-F")
    p, ev, sh = run("A", cfg=ON, eid="VET-ASX-H")
    assert p is not None and p["asx_a_half"] is True and p["asx_a_fraction"] == 0.5
    assert abs(p["risk_pct"] - BK.RISK_A_PLUS / 2) < 1e-9 and p["shares"] == full["shares"] // 2 and sh == []
def test_gate_on_half_of_capped_aplus_position(run):
    """Tight stop: the 40% seat notional cap binds on A+. Half mode is still exactly half of that capped A+ position (no 1.5% A cap-bind lift)."""
    full, _, _ = run("A+", cfg=ON, eid="VET-ASX-CF", stop=44.0)
    p, ev, _ = run("A", cfg=ON, eid="VET-ASX-CH", stop=44.0)
    assert p is not None and p["shares"] == full["shares"] // 2
def test_asx_A_short_always_rejected(run):
    for cfg, eid in ((None, "S1"), (ON, "S2")):
        p, ev, sh = run("A", side="SHORT", cfg=cfg, eid=eid)
        assert p is None and ev[2].startswith(AG.REASON_SHORT) and sh == []
def test_us_A_unaffected(run):
    p, ev, sh = run("A", ticker="XLE", eid="VET-US-1")
    assert (ev is None or not str(ev[2]).startswith("asx_")) and sh == []


# ---- report ----
def _b(d, o, h, l, c): return dict(d=d, o=o, h=h, l=l, c=c)
SIG = dict(id="X1", utc="2026-12-01T01:00:00+00:00", seat="price_action", ticker="BHP.AX", side="LONG", entry=45.0, stop=43.0, target=50.0)
def test_sim_target_stop_time_notfilled():
    tgt = AR.simulate(SIG, [_b("2026-12-01", 45, 46, 44, 45), _b("2026-12-02", 45.5, 46, 44.8, 45.8), _b("2026-12-03", 46, 50.5, 45.9, 50.2)], cost_rt=0)
    assert tgt["status"] == "target" and tgt["r"] == 2.5 and tgt["fill_d"] == "2026-12-02"   # signal-day bar ignored
    stp = AR.simulate(SIG, [_b("2026-12-02", 45.5, 50.5, 42.5, 45)], cost_rt=0); assert stp["status"] == "stop" and stp["r"] == -1.0   # two-sided bar -> stop
    gap = AR.simulate(SIG, [_b("2026-12-02", 45.5, 46, 44.9, 45), _b("2026-12-03", 42, 42.5, 41, 42)], cost_rt=0); assert gap["exit_px"] == 42 and gap["r"] == -1.5
    nf = AR.simulate(SIG, [_b("2026-12-02", 46, 47, 45.5, 46.5), _b("2026-12-03", 47, 48, 46, 47)]); assert nf["status"] == "not_filled" and nf["r"] is None
    bars = [_b("2026-12-%02d" % (i + 2), 45, 45.5, 44.5, 45.2) for i in range(12)]
    tm = AR.simulate(SIG, bars, cost_rt=0); assert tm["status"] == "time" and tm["exit_d"] == "2026-12-11" and tm["r"] == 0.1
    op = AR.simulate(SIG, bars[:3], cost_rt=0); assert op["status"] == "open"
def test_costs_reduce_r():
    r = AR.simulate(SIG, [_b("2026-12-02", 45.5, 50.5, 44.8, 50)])["r"]; assert abs(r - (2.5 - 45 * AR.ASX_COST_RT / 2)) < 1e-3
def test_build_report_and_markdown():
    s2 = dict(SIG, id="X2", utc="2026-12-08T01:00:00+00:00")
    bars = {"BHP.AX": [_b("2026-12-02", 45.5, 50.5, 44.8, 50), _b("2026-12-09", 45, 45.5, 42.5, 43)]}
    book = {"seats": {"price_action": {"positions": {}, "closed": [dict(id="H1", ticker="CBA.AX", asx_a_half=True, risk_aud=10000, pnl_aud=15000, status="closed", closed_utc="x")]}}}
    rep = AR.build([SIG, s2], bars_fn=lambda s, d: bars.get(s), book=book, now=dt.datetime(2026, 12, 9, 8, 0, tzinfo=U))
    assert rep["rejected"]["n_signals"] == 2 and rep["rejected"]["closed"]["n"] == 2 and rep["week_complete"] is True
    assert rep["armed_half"]["closed"]["total_r"] == 1.5 and rep["gate"]["asx_a_grade_half_size"] is False
    md = AR.to_markdown(rep); assert "Gate `asx_a_grade_half_size` is **OFF**" in md and "BHP.AX" in md and "week complete" in md
    rep2 = AR.build([s2], bars_fn=lambda s, d: bars.get(s), now=dt.datetime(2026, 12, 9, 8, 0, tzinfo=U)); assert rep2["week_complete"] is False
def test_report_cli_writes_only_to_out(tmp_path):
    sh = tmp_path / "s.jsonl"; sh.write_text(json.dumps(SIG) + "\n")
    assert AR.main(["--shadow", str(sh), "--book", str(tmp_path / "none.json"), "--out", str(tmp_path / "out")],
                   bars_fn=lambda s, d: [_b("2026-12-02", 45.5, 50.5, 44.8, 50)]) == 0
    j = json.load(open(tmp_path / "out" / "asx_a_report.json")); assert j["rejected"]["closed"]["n"] == 1
    assert (tmp_path / "out" / "asx_a_report.md").exists()
