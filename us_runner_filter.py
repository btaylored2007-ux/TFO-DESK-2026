#!/usr/bin/env python3
"""US hunt: liquidity/spread filter + RUNNER pre-filter (PAPER ONLY, plan stage only).

Why (Brent 2026-12-09 thread "Fix US scanner missing runners"): the US hunt only ever analysed the top CAND_N (40) rows of
ranked.csv by rank_score. rank_score is a swing/trend score (MA stack, ADX, RSI near 62, roc20/60) with an extension
penalty above 3 ATR from the 20dMA, so a liquid name gapping on 3-10x volume sits hundreds of places down the list and never
reaches the plan/clearance. Meanwhile nothing measured spread, so thin names (e.g. a 2.2% spread) could take a slot.

This module owns no trading logic and changes no execution setting. It only decides which scan rows reach the existing
plan pipeline (quick_screen -> build_candidate -> clearance), where every gate and the A+ grade bar still apply:
  * spread_pct(row, bars, quote) best spread: scan column, else live bid/ask (open_gates.live_spread_bp), else a coarse
                                 Abdi-Ranaldo daily high-low estimate
  * liquidity_block(...)         [] = pass; US candidates with QUOTED spread > US_MAX_SPREAD_PCT (1.0%), or only an estimate
                                 > EST_MAX_SPREAD_PCT (2.5%), are cut ("liquidity: ...")
  * runner_rows(rows, ...)       row-only pre-pass (relvol, ADV, price, float, move) -> bars check (day move/gap, spread)
                                 -> ranked runner list, promoted into the candidate pool even when outside the top CAND_N
Defaults live in DEFAULTS; state/hunt_orch/config.json key "runner_prefilter" overrides any of them (enabled=false turns
promotion off; the spread filter has its own key us_max_spread_pct)."""
import math, statistics

DEFAULTS = dict(
    enabled=True,
    min_move_pct=4.0,        # |gap| or |last-session move| >= 4%
    min_relvol=2.0,          # last session volume >= 2x its 20d average (scan relvol)
    min_adv_usd=20e6,        # runners must be genuinely liquid: 20d avg $ volume >= US$20M
    min_px=5.0,
    min_float_sh=5e6,        # when float is known: sub-5M floats are halt/squeeze prone -> not promoted
    max_spread_pct=0.50,     # runners need a tight market: QUOTED spread <= 0.50%
    max_est_spread_pct=1.50, # ...or, with no quote, the daily-bar estimate <= 1.50% (coarse; live spread re-checked at the open)
    max_promote=10,          # at most 10 runners added on top of the normal CAND_N pool
    bars_check_max=60,       # at most 60 row-level runners get a daily-bar check (network cost bound)
    bonus_max=0.25,          # score lift for a promoted runner (same size as CAT_BONUS); grade/clearance unchanged
)
US_MAX_SPREAD_PCT = 1.0      # all US hunt candidates: est. spread > 1.0% = too thin for a A$5k-risk ticket
SPREAD_COLS = ("spread_pct", "spread_bp", "quoted_spread_bp")
GAP_COLS = ("pm_gap_pct", "gap_pct")
EST_BARS = 60
EST_MAX_SPREAD_PCT = 2.5   # estimate-only cut: a daily-bar estimate above 2.5% is a thin market even after its noise


def fnum(x, d=None):
    try:
        v = float(x); return v if v == v and not math.isinf(v) else d
    except Exception: return d


def settings(cfg=None):
    s = dict(DEFAULTS); s.update({k: v for k, v in ((cfg or {}).get("runner_prefilter") or {}).items() if k in DEFAULTS})
    return s


def hl_spread_est_pct(bars, n=EST_BARS):
    """Abdi-Ranaldo (2017) close-high-low spread estimate over the last n daily bars, % of price. None if uncomputable.
    Daily-bar estimators are noisy and biased up on volatile names (simulated: a 5bp-spread name at 6%/day vol reads ~0.3%
    median / ~2.5% p90 over 60 bars), so this is only a coarse thin-market screen (EST_MAX_SPREAD_PCT), never the fine one."""
    b = [x for x in (bars or [])[-n:] if fnum(x.get("h")) and fnum(x.get("l")) and fnum(x.get("c")) and x["l"] > 0 and x["h"] >= x["l"]]
    if len(b) < 20 or len(set(x["c"] for x in b)) < 3: return None   # too short / no price movement (stale or synthetic tape)
    eta = [(math.log(x["h"]) + math.log(x["l"])) / 2 for x in b]; c = [math.log(x["c"]) for x in b]
    v = [(c[t] - eta[t]) * (c[t] - eta[t + 1]) for t in range(len(b) - 1)]
    return round(100 * math.sqrt(max(4 * sum(v) / len(v), 0.0)), 3)


def spread_pct(r, bars=None, quote_fn=None):
    """(spread %, source, quoted?) A quoted spread on the scan row wins, then a live quote (quote_fn(sym) -> bp or None),
    else the daily-bar estimate; else (None, 'unknown', False)."""
    v = fnum(r.get("spread_pct"))
    if v is not None and v >= 0: return round(v, 3), "scan spread_pct", True
    for c in ("spread_bp", "quoted_spread_bp"):
        v = fnum(r.get(c))
        if v is not None and v >= 0: return round(v / 100.0, 3), f"scan {c}", True
    if quote_fn:
        try: bp = fnum(quote_fn(r.get("sym")))
        except Exception: bp = None
        if bp is not None and bp >= 0: return round(bp / 100.0, 3), "live bid/ask", True
    e = hl_spread_est_pct(bars)
    return (e, "daily high-low estimate", False) if e is not None else (None, "unknown", False)


def spread_ok(sp, quoted, max_quoted_pct, max_est_pct=None):
    """Quoted spread is held to max_quoted_pct; an estimate only to the coarse max_est_pct; unknown passes (flagged)."""
    if sp is None: return True
    return sp <= (max_quoted_pct if quoted else (EST_MAX_SPREAD_PCT if max_est_pct is None else max_est_pct))


def liquidity_block(r, bars=None, max_spread_pct=US_MAX_SPREAD_PCT, quote_fn=None, max_est_pct=None):
    """US hunt liquidity/spread filter. [] = pass. Unknown spread passes (open gate (7) still checks the live spread)."""
    sp, src, q = spread_pct(r, bars, quote_fn)
    r["spread_est_pct"] = sp; r["spread_src"] = src
    if not spread_ok(sp, q, max_spread_pct, max_est_pct):
        lim = max_spread_pct if q else (EST_MAX_SPREAD_PCT if max_est_pct is None else max_est_pct)
        return [f"liquidity: spread {sp:.2f}% > {lim:.2f}% ({src})"]
    return []


def day_move_pct(r, bars=None):
    """Signed % move that makes a runner: pre-market/opening gap column if the scan has one, else last session close-to-close."""
    for c in GAP_COLS:
        v = fnum(r.get(c))
        if v is not None: return round(v, 2), c
    b = [x for x in (bars or []) if fnum(x.get("c"))]
    if len(b) >= 2 and b[-2]["c"] > 0: return round((b[-1]["c"] / b[-2]["c"] - 1) * 100, 2), "last session close/close"
    return None, "unknown"


def row_prepass(r, s):
    """Cheap row-only test (no network). Returns (ok, reason)."""
    if r.get("venue") != "ibkr": return False, "not US"
    if r.get("dir") not in ("long", "short"): return False, "no direction"
    px, adv, rv = fnum(r.get("px")), fnum(r.get("adv_usd")), fnum(r.get("relvol"))
    if px is None or px < s["min_px"]: return False, f"px < {s['min_px']:g}"
    if adv is None or adv < s["min_adv_usd"]: return False, f"ADV < US${s['min_adv_usd']/1e6:.0f}M"
    if rv is None or rv < s["min_relvol"]: return False, f"relvol < {s['min_relvol']:g}"
    fl = fnum(r.get("float_sh"))
    if fl is not None and fl < s["min_float_sh"]: return False, f"float {fl/1e6:.1f}M < {s['min_float_sh']/1e6:.0f}M"
    g = next((fnum(r.get(c)) for c in GAP_COLS if fnum(r.get(c)) is not None), None)
    roc5 = fnum(r.get("roc5"), 0)
    if g is not None and abs(g) < s["min_move_pct"]: return False, "gap below min"
    if g is None and abs(roc5) < s["min_move_pct"]: return False, "no move (roc5) >= min"   # a 1-day move >= min shows in roc5 too
    return True, None


def runner_score(m):
    """0..1: bigger aligned move, higher relvol, smaller float -> higher. Ranking among runners only."""
    mv = min(abs(m["move_pct"]) / 15.0, 1.0); rv = min(math.log(max(m["relvol"], 1.0)) / math.log(10.0), 1.0)
    fl = m.get("float_sh"); fs = 0.5 if fl is None else max(0.0, min(1.0, 1.0 - math.log10(max(fl, 1e6) / 1e7) / 2.0))
    return round(0.45 * mv + 0.40 * rv + 0.15 * fs, 4)


def runner_rows(rows, bars_fn, s, exclude=(), quote_fn=None):
    """rows: ranked.csv US rows. Returns (runners, log). runners = [(row, metrics)] best first, <= max_promote.
    A runner must: pass the row pre-pass, move >= min_move_pct IN its scan direction, and have est. spread <= max_spread_pct."""
    pre, rej = [], {}
    for r in rows:
        if r.get("sym") in exclude: continue
        ok, why = row_prepass(r, s)
        if ok: pre.append(r)
        elif why not in ("not US", "no direction"): rej[why] = rej.get(why, 0) + 1
    pre.sort(key=lambda r: -fnum(r.get("relvol"), 0))
    out, cut = [], []
    for r in pre[: int(s["bars_check_max"])]:
        bars = bars_fn(r["sym"])
        mv, mv_src = day_move_pct(r, bars)
        sgn = 1 if r["dir"] == "long" else -1
        if mv is None or sgn * mv < s["min_move_pct"]:
            cut.append(dict(ticker=r["sym"], reason=f"move {mv}% ({mv_src}) not >= {s['min_move_pct']:g}% in {r['dir']} direction")); continue
        sp, sp_src, q = spread_pct(r, bars, quote_fn)
        if sp is None or not spread_ok(sp, q, s["max_spread_pct"], s["max_est_spread_pct"]):
            cut.append(dict(ticker=r["sym"], reason=f"spread {sp}% ({sp_src}) too wide or unknown")); continue
        m = dict(move_pct=mv, move_src=mv_src, relvol=fnum(r.get("relvol"), 0), adv_usd=fnum(r.get("adv_usd")), float_sh=fnum(r.get("float_sh")),
                 spread_pct=sp, spread_src=sp_src, spread_quoted=q)
        m["runner_score"] = runner_score(m)
        out.append((r, m))
    out.sort(key=lambda x: -x[1]["runner_score"])
    return out[: int(s["max_promote"])], dict(row_prepass=len(pre), bars_checked=min(len(pre), int(s["bars_check_max"])), row_rejects=rej,
                                              bars_cut=cut[:50], promoted=[x[0]["sym"] for x in out[: int(s["max_promote"])]])
