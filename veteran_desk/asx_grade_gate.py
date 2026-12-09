"""ASX A-grade gate (Brent, 2026-12-09: "ASX A-grade at half size only after a week of results").

Policy for NEW veteran-desk arms on the ASX venue:
  * A+          -> unchanged, full size (this module never touches A+ sizing).
  * A, SHORT    -> rejected 'asx_long_only' (ASX stays long-only; never half-sized).
  * A, LONG     -> config flag OFF (default): rejected 'asx_a_grade_gated_off' and written to a shadow log, so the
                   week of evidence can be reviewed with asx_a_report.py.
                   config flag ON: sized exactly as A+ (every A+ cap applies), then `size_fraction` (default 0.5) of that position.
  * Any other venue or grade -> 'pass' (no change).

The flag lives in veteran_desk/config/asx_grade_gate.json and defaults to false. Missing/unreadable config = OFF (fail closed).
Paper books only: nothing here talks to a broker or changes live mode.
"""
import datetime as dt, json, os

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config", "asx_grade_gate.json")
DEFAULTS = {"asx_a_grade_half_size": False, "size_fraction": 0.5}
REASON_OFF = "asx_a_grade_gated_off"
REASON_SHORT = "asx_long_only"


def load_config(path=None):
    """Config dict. Anything missing or unreadable -> defaults (flag OFF). size_fraction clamped to (0, 0.5]."""
    cfg = dict(DEFAULTS)
    try:
        with open(path or CONFIG_PATH) as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            cfg["asx_a_grade_half_size"] = raw.get("asx_a_grade_half_size") is True   # only a real JSON true switches it on
            try: cfg["size_fraction"] = float(raw.get("size_fraction", DEFAULTS["size_fraction"]))
            except (TypeError, ValueError): pass
    except Exception:
        return dict(DEFAULTS)
    if not (0 < cfg["size_fraction"] <= 0.5): cfg["size_fraction"] = DEFAULTS["size_fraction"]   # never more than half
    return cfg


def decide(side, grade, venue, cfg=None):
    """dict(action='pass'|'reject'|'half', reason, fraction, shadow). shadow=True -> log the rejected signal for the report."""
    if venue != "ASX" or grade != "A":
        return dict(action="pass", reason=None, fraction=1.0, shadow=False)
    if side != "LONG":
        return dict(action="reject", reason=REASON_SHORT + ": ASX A-grade short never armed (ASX is long-only)", fraction=0.0, shadow=False)
    cfg = load_config() if cfg is None else cfg
    if not cfg.get("asx_a_grade_half_size"):
        return dict(action="reject", reason=REASON_OFF + ": ASX A-grade needs A+ until the half-size gate is switched on (config/asx_grade_gate.json)",
                    fraction=0.0, shadow=True)
    return dict(action="half", reason=None, fraction=float(cfg["size_fraction"]), shadow=False)


def shadow_path(base=None, thf=None):
    base = base or os.path.dirname(HERE)
    thf = (os.environ.get("THF_DESK") == "1") if thf is None else thf
    return os.path.join(base, "state", "thf" if thf else "veteran_desk", "asx_a_shadow.jsonl")


def log_rejection(e, seat, reason, t, path=None):
    """Append one rejected ASX A-grade signal (deduped by id). Best effort: never raises into the tick."""
    path = path or shadow_path()
    try:
        if os.path.exists(path):
            with open(path) as f:
                if any(json.loads(l).get("id") == e.get("id") for l in f if l.strip()): return False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = dict(id=e.get("id"), utc=t.isoformat() if isinstance(t, dt.datetime) else str(t), seat=seat, ticker=e.get("ticker"), side=e.get("side"),
                   grade=e.get("grade"), entry=e.get("entry"), stop=e.get("stop"), target=e.get("target"), order_type=e.get("order_type"),
                   book="thf" if os.environ.get("THF_DESK") == "1" else "veteran", mode="paper", reason=reason)
        with open(path, "a") as f: f.write(json.dumps(rec) + "\n")
        return True
    except Exception:
        return False
