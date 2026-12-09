"""ASX A-grade evidence report (asx_a_gate_20261209).

Answers Brent's question "after a week, would ASX A-grade at half size have paid?":
  1. REJECTED signals (gate OFF) from state/<book>/asx_a_shadow.jsonl, each walked forward on daily bars
     (shadow fill / stop / target / time exit) and scored in R and in A$ at half of A+ size.
  2. ARMED half-size positions (gate ON) from the paper book: realised R / A$ for closed, mark for open.

Shadow rules (conservative, long-only):
  * fill: limit = first bar with low <= entry inside the arm window; stop_limit = first bar with high >= entry. Fill at entry.
  * after fill: stop and target on the same bar -> stop (worst case). Gap below the stop -> exit at that bar's open.
  * not stopped / no target within HOLD_BARS -> exit at that bar's close ('time'); fewer bars so far -> 'open', marked at last close.
  * costs: round trip ASX_COST_RT of notional deducted from each filled trade.

Usage: python -m veteran_desk.asx_a_report [--days 7] [--thf] [--out DIR]
Writes asx_a_report.json + asx_a_report.md into reports/veteran_desk/ (or --out). Read-only on books and the shadow log.
"""
import argparse, datetime as dt, json, os, sys

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
if ROOT not in sys.path: sys.path.insert(0, ROOT)
from veteran_desk import asx_grade_gate as AG

ARM_BARS = 2          # arm window ~48h = 2 ASX sessions
HOLD_BARS = 10        # matches the seats' 10-daily-bar time stop
ASX_COST_RT = 0.0036  # IBKR ASX 0.08%/side + 10bp slip/side (asx_hunt48 cost model), as a fraction of notional
EVIDENCE_DAYS = 7     # Brent: "only after a week of results"
HALF_RISK_PCT = 0.02  # A+ 4% x 0.5, on a A$500k seat seed -> A$10,000 per R (for the A$ column only)
SEAT_SEED_AUD = 500000.0


def _parse_utc(s):
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except Exception:
        return None


def bars_paid(sym, start):
    """Daily bars (d, o, h, l, c) from `start` (date) onward via data_layer (EODHD paid-first; no direct Yahoo). None on failure."""
    try:
        from veteran_desk import data_layer as DL
        rows = DL.eod_rows(sym, start.isoformat())
        return [dict(d=r[0], o=r[1], h=r[2], l=r[3], c=r[4]) for r in rows] or None
    except Exception:
        return None


def simulate(sig, bars, hold=HOLD_BARS, arm=ARM_BARS, cost_rt=ASX_COST_RT):
    """Shadow outcome for one LONG signal on bars strictly AFTER the signal day. Returns dict(status, r, fill_d, exit_d, exit_px)."""
    try: entry, stop, target = float(sig["entry"]), float(sig["stop"]), float(sig["target"])
    except Exception: return dict(status="bad_levels", r=None)
    r0 = entry - stop
    if r0 <= 0: return dict(status="bad_levels", r=None)
    t0 = _parse_utc(sig.get("utc")); d0 = t0.date().isoformat() if t0 else ""
    bars = [b for b in (bars or []) if b.get("d", "") > d0]
    if not bars: return dict(status="no_data", r=None)
    stop_entry = sig.get("order_type") == "stop_limit"
    fi = next((i for i, b in enumerate(bars[:arm]) if (b["h"] >= entry if stop_entry else b["l"] <= entry)), None)
    if fi is None: return dict(status="not_filled" if len(bars) >= arm else "pending", r=None)
    cost_r = entry * cost_rt / r0
    def _out(status, i, px):
        return dict(status=status, r=round((px - entry) / r0 - cost_r, 3), fill_d=bars[fi]["d"], exit_d=bars[i]["d"], exit_px=round(px, 4))
    for i in range(fi, len(bars)):
        b = bars[i]
        if i > fi and b["o"] <= stop: return _out("stop", i, b["o"])     # gapped through the stop
        if b["l"] <= stop: return _out("stop", i, stop)                   # stop first on a two-sided bar
        if i > fi and b["o"] >= target: return _out("target", i, b["o"])
        if b["h"] >= target: return _out("target", i, target)
        if i - fi + 1 >= hold: return _out("time", i, b["c"])
    return _out("open", len(bars) - 1, bars[-1]["c"])


def load_shadow(path):
    out = []
    try:
        with open(path) as f:
            for l in f:
                if l.strip():
                    try: out.append(json.loads(l))
                    except ValueError: pass
    except FileNotFoundError:
        pass
    return out


def armed_half(book):
    """Half-size ASX A positions from a paper book dict: open + closed rows tagged asx_a_half."""
    rows = []
    for seat, B in ((book or {}).get("seats") or {}).items():
        for p in list((B.get("positions") or {}).values()) + list(B.get("closed") or []):
            if not p.get("asx_a_half"): continue
            risk = p.get("risk_aud") or 0
            pnl = p.get("pnl_aud") if p.get("pnl_aud") is not None else p.get("net_pnl_aud")
            r = round(pnl / risk, 3) if (pnl is not None and risk) else None
            rows.append(dict(id=p.get("id"), seat=seat, ticker=p.get("ticker"), status=p.get("status"), exit_reason=p.get("exit_reason"),
                             risk_aud=risk, pnl_aud=pnl, r=r, armed_utc=p.get("armed_utc"), closed_utc=p.get("closed_utc")))
    return rows


def _stats(rs):
    rs = [r for r in rs if r is not None]
    if not rs: return dict(n=0, wins=0, win_rate=None, avg_r=None, total_r=0.0)
    w = sum(1 for r in rs if r > 0)
    return dict(n=len(rs), wins=w, win_rate=round(w / len(rs), 3), avg_r=round(sum(rs) / len(rs), 3), total_r=round(sum(rs), 3))


def build(shadow, bars_fn=bars_paid, book=None, now=None, days=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    if days: shadow = [s for s in shadow if (_parse_utc(s.get("utc")) or now) >= now - dt.timedelta(days=days)]
    rows, cache = [], {}
    for s in shadow:
        t0 = _parse_utc(s.get("utc"))
        sym = s.get("ticker")
        if sym not in cache: cache[sym] = bars_fn(sym, (t0 or now).date() - dt.timedelta(days=1)) if t0 else None
        res = simulate(s, cache[sym]) if s.get("side") == "LONG" else dict(status="short_ignored", r=None)
        rows.append(dict(s, **res, aud_at_half=round(res["r"] * SEAT_SEED_AUD * HALF_RISK_PCT, 2) if res.get("r") is not None else None))
    utcs = sorted(t for t in (_parse_utc(s.get("utc")) for s in shadow) if t)
    span = (utcs[-1] - utcs[0]).total_seconds() / 86400 if len(utcs) > 1 else 0.0
    covered = (now - utcs[0]).total_seconds() / 86400 if utcs else 0.0
    closed = [r["r"] for r in rows if r.get("status") in ("stop", "target", "time")]
    arm = armed_half(book)
    status_counts = {}
    for r in rows: status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1
    return dict(generated_utc=now.isoformat(), gate=AG.load_config(), evidence_days_needed=EVIDENCE_DAYS,
                days_covered=round(covered, 1), signal_span_days=round(span, 1), week_complete=covered >= EVIDENCE_DAYS,
                rejected=dict(n_signals=len(rows), by_status=status_counts, closed=_stats(closed),
                              incl_open=_stats([r["r"] for r in rows if r.get("status") in ("stop", "target", "time", "open")]),
                              aud_at_half_closed=round(sum(r["aud_at_half"] for r in rows if r.get("status") in ("stop", "target", "time")), 2)),
                armed_half=dict(n=len(arm), closed=_stats([a["r"] for a in arm if a.get("closed_utc")]), rows=arm),
                rows=rows)


def to_markdown(rep):
    g, rj, ah = rep["gate"], rep["rejected"], rep["armed_half"]
    c = rj["closed"]
    def f(x, fmt="%.2f"): return "-" if x is None else fmt % x
    L = ["# ASX A-grade evidence report", "",
         "Generated %s. Gate `asx_a_grade_half_size` is **%s** (size fraction %.2f of A+)." % (rep["generated_utc"][:16] + "Z", "ON" if g["asx_a_grade_half_size"] else "OFF", g["size_fraction"]),
         "Evidence window: %.1f of %d days covered (%s)." % (rep["days_covered"], rep["evidence_days_needed"], "week complete, ready for review" if rep["week_complete"] else "keep collecting"), "",
         "## Rejected A-grade signals (shadow results)", "",
         "%d signals: %s." % (rj["n_signals"], ", ".join("%s %d" % kv for kv in sorted(rj["by_status"].items())) or "none"),
         "Closed: %d trades, win rate %s, avg %sR, total %sR (about A$%s at half of A+ size, after costs)." % (c["n"], f(c["win_rate"] and c["win_rate"] * 100, "%.0f%%"), f(c["avg_r"]), f(c["total_r"]), "{:,.0f}".format(rj["aud_at_half_closed"])),
         "", "| Signal UTC | Seat | Ticker | Entry | Stop | Target | Result | R | Exit |", "|---|---|---|---|---|---|---|---|---|"]
    for r in rep["rows"]:
        L.append("| %s | %s | %s | %s | %s | %s | %s | %s | %s |" % (str(r.get("utc"))[:16], r.get("seat"), r.get("ticker"), r.get("entry"), r.get("stop"), r.get("target"),
                                                               r.get("status"), f(r.get("r")), r.get("exit_d") or "-"))
    L += ["", "## Armed at half size (gate ON)", ""]
    if not ah["n"]: L.append("None yet (gate has been off).")
    else:
        L.append("%d positions; closed %d, avg %sR, total %sR." % (ah["n"], ah["closed"]["n"], f(ah["closed"]["avg_r"]), f(ah["closed"]["total_r"])))
        for a in ah["rows"]: L.append("- %s %s %s: %s R=%s" % (a["seat"], a["ticker"], a["id"], a.get("exit_reason") or a.get("status"), f(a["r"])))
    L += ["", "Shadow rules: limit fills when low <= entry within 2 sessions; stop wins a two-sided bar; time exit after 10 daily bars; ASX costs 0.36% round trip.", ""]
    return "\n".join(L)


def main(argv=None, bars_fn=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=float, default=None, help="only signals from the last N days")
    ap.add_argument("--thf", action="store_true", help="THF book (state/thf) instead of the veteran desk")
    ap.add_argument("--shadow", default=None); ap.add_argument("--book", default=None); ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    shadow = load_shadow(a.shadow or AG.shadow_path(ROOT, a.thf))
    bp = a.book or (os.path.join(ROOT, "state", "thf", "thf_book.json") if a.thf else os.path.join(ROOT, "reports", "veteran_desk_book.json"))
    try: book = json.load(open(bp))
    except Exception: book = None
    rep = build(shadow, bars_fn=bars_fn or bars_paid, book=book, days=a.days)
    out = a.out or os.path.join(ROOT, "reports", "veteran_desk")
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "asx_a_report.json"), "w") as f: json.dump(rep, f, indent=1)
    md = to_markdown(rep)
    with open(os.path.join(out, "asx_a_report.md"), "w") as f: f.write(md)
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
