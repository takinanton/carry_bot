""
import argparse
import json
import os
import sys

import carry
from carry import (
    VENUES,
    RISK_BUDGET_PCT,
    BASIS_SHOCK_PCT,
    MIN_NET_SPREAD_ANN,
    OI_CAP_PCT,
    _norm_coin,
)

HOURS_Y = 24 * 365
DAYS_Y = 365
PERIODS_PER_YEAR = {
    "HL": HOURS_Y, "Extended": HOURS_Y, "Pacifica": HOURS_Y,
    "Nado": DAYS_Y,
}

L_BUDGET = RISK_BUDGET_PCT / BASIS_SHOCK_PCT

NOTIONAL_TOL = 0.15

OPEN_DT_TOL = 300.0

SIZING_TOL = 0.01

SPREAD_DRIFT_TOL = float(getattr(carry, "RESELECT_BAND_ANN", 1.5))

def _leg_side(f):
    ""
    s = f.get("side")
    if s:
        s = str(s).upper()
        if s in ("LONG", "BUY", "B", "+"):
            return "LONG"
        if s in ("SHORT", "SELL", "S", "-"):
            return "SHORT"
    szi = f.get("szi")
    try:
        szi = float(szi)
    except (TypeError, ValueError):
        return None
    if szi > 0:
        return "LONG"
    if szi < 0:
        return "SHORT"
    return None

def _num(x):
    try:
        v = float(x)
        return v
    except (TypeError, ValueError):
        return None

def _within(a, b, tol):
    ""
    if a is None or b is None:
        return False
    m = max(abs(a), abs(b))
    if m == 0:
        return True
    return abs(a - b) <= tol * m

def pair_fills(fills):
    ""
    by_coin = {}
    for f in fills:
        coin = _norm_coin(f.get("coin"))
        by_coin.setdefault(coin, []).append(f)

    pairs, naked = [], []
    for coin, legs in by_coin.items():
        longs = [f for f in legs if _leg_side(f) == "LONG"]
        shorts = [f for f in legs if _leg_side(f) == "SHORT"]
        unknown = [f for f in legs if _leg_side(f) is None]
        for f in unknown:
            naked.append({"coin": coin, "side": "UNKNOWN", "venue": f.get("venue"), "fill": f})

        if len(longs) == 1 and len(shorts) == 1 and longs[0].get("venue") != shorts[0].get("venue"):
            pairs.append({"coin": coin, "long": longs[0], "short": shorts[0]})
            continue

        for f in longs:
            naked.append({"coin": coin, "side": "LONG", "venue": f.get("venue"), "fill": f})
        for f in shorts:
            naked.append({"coin": coin, "side": "SHORT", "venue": f.get("venue"), "fill": f})
    return pairs, naked

def _fee_ann(short_venue, long_venue):
    ""
    sv, lv = VENUES.get(short_venue), VENUES.get(long_venue)
    if not sv or not lv:
        return None
    rt_bps = 2 * (sv["taker_bps"] + lv["taker_bps"])
    return (rt_bps / 100.0) * (365.0 / 90.0)

def entry_net_spread(pair):
    ""
    sf = _num(pair["short"].get("entry_funding_ann"))
    lf = _num(pair["long"].get("entry_funding_ann"))
    fee = _fee_ann(pair["short"].get("venue"), pair["long"].get("venue"))
    if sf is None or lf is None or fee is None:
        return None, None, None
    gross = sf - lf
    return gross - fee, gross, fee

def realized_net_spread(pair):
    ""
    lng, sht = pair["long"], pair["short"]
    rl = _num(lng.get("realized_funding_usd"))
    rs = _num(sht.get("realized_funding_usd"))
    notl = _num(lng.get("notional_usd"))
    nots = _num(sht.get("notional_usd"))
    hold = _num(lng.get("hold_secs")) or _num(sht.get("hold_secs"))
    detail = {"realized_long_usd": rl, "realized_short_usd": rs, "hold_secs": hold}
    if rl is None or rs is None or hold is None or not hold:
        detail["reason"] = "realized funding / hold unavailable"
        return None, detail
    notional = notl or nots
    if not notional:
        detail["reason"] = "leg notional unavailable for annualisation"
        return None, detail
    hold_yr = hold / (365.0 * 24 * 3600)
    if hold_yr <= 0:
        detail["reason"] = "non-positive hold"
        return None, detail
    realized_gross_ann = (rl + rs) / notional / hold_yr * 100.0
    fee = _fee_ann(sht.get("venue"), lng.get("venue")) or 0.0
    net = realized_gross_ann - fee
    detail.update(realized_gross_ann=round(realized_gross_ann, 3),
                  fee_ann=round(fee, 3), net=round(net, 3))
    return net, detail

def check_delta_neutral(pair):
    ""
    lng, sht = pair["long"], pair["short"]
    reasons = []
    lv, sv = lng.get("venue"), sht.get("venue")
    if lv == sv:
        reasons.append(f"both legs on SAME venue {lv} (not cross-DEX)")
    notl, nots = _num(lng.get("notional_usd")), _num(sht.get("notional_usd"))
    if not _within(notl, nots, NOTIONAL_TOL):
        reasons.append(f"notional imbalance long={notl} short={nots} (> {NOTIONAL_TOL:.0%} drift → not delta-neutral)")
    tl, ts = _num(lng.get("entry_ts")), _num(sht.get("entry_ts"))
    if tl is not None and ts is not None and abs(tl - ts) > OPEN_DT_TOL:
        reasons.append(f"legs opened {abs(tl - ts):.0f}s apart (> {OPEN_DT_TOL:.0f}s → not one atomic pair)")
    return (len(reasons) == 0), reasons

def check_funding_sign(pair):
    ""
    sf = _num(pair["short"].get("entry_funding_ann"))
    lf = _num(pair["long"].get("entry_funding_ann"))
    if sf is None or lf is None:
        return None, [f"entry funding missing (short={sf} long={lf}) — cannot verify sign"]
    if sf > lf:
        return True, []
    return False, [f"INVERTED: short-venue funding {sf:.2f} <= long-venue funding {lf:.2f} "
                   f"(SHORT must be the HIGH-funding venue, LONG the LOW — we are PAYING the spread)"]

def check_sizing(pair, equity=None, n_pairs=None):
    ""
    lng, sht = pair["long"], pair["short"]
    reasons = []
    notl, nots = _num(lng.get("notional_usd")), _num(sht.get("notional_usd"))
    leg_max = max([x for x in (notl, nots) if x is not None], default=None)

    eq = _num(equity) if equity is not None else (
        _num(lng.get("equity_usd")) or _num(sht.get("equity_usd")))
    npr = n_pairs if n_pairs is not None else (
        lng.get("n_pairs") or sht.get("n_pairs"))

    budget_ok = True
    if eq and npr:
        w = L_BUDGET * eq / float(npr)
        if leg_max is not None and leg_max > w * (1 + SIZING_TOL):
            budget_ok = False
            reasons.append(f"OVERSIZE vs basis-tail-budget: leg {leg_max:,.0f} > target w={w:,.0f} "
                           f"(L={L_BUDGET:.1f}× · eq {eq:,.0f} / {npr} pairs)")

    oi_ok = True
    oi_l, oi_s = _num(lng.get("oi_usd")), _num(sht.get("oi_usd"))
    known = [x for x in (oi_l, oi_s) if x is not None and x > 0]
    if known and leg_max is not None:
        cap = OI_CAP_PCT * min(known)
        if leg_max > cap * (1 + SIZING_TOL):
            oi_ok = False
            reasons.append(f"OVERSIZE vs OI-cap: leg {leg_max:,.0f} > {OI_CAP_PCT:.0%}·min(OI)={cap:,.0f}")

    if eq is None and npr is None and not known:
        return None, ["no equity/n_pairs/OI inputs — sizing not checkable"]
    return (budget_ok and oi_ok), reasons

def check_realized_vs_predicted(pair):
    ""
    entry_net, _g, _f = entry_net_spread(pair)
    realized_net, rdetail = realized_net_spread(pair)
    extras = {"entry_net": entry_net, "realized_net": realized_net,
              "delta": (None if (entry_net is None or realized_net is None)
                        else round(realized_net - entry_net, 3)),
              "realized_detail": rdetail}
    if entry_net is None:
        return None, ["entry net spread not computable (funding missing)"], extras
    if realized_net is None:
        return None, [rdetail.get("reason", "realized spread not computable")], extras
    delta = realized_net - entry_net

    if delta < -SPREAD_DRIFT_TOL and realized_net < MIN_NET_SPREAD_ANN:
        return False, [f"SPREAD COLLAPSE: realized {realized_net:.2f}%/yr vs entry {entry_net:.2f}%/yr "
                       f"(Δ={delta:+.2f}, > {SPREAD_DRIFT_TOL:.1f}%/yr drift AND < floor "
                       f"{MIN_NET_SPREAD_ANN:.1f}%/yr — carry did not materialise)"], extras
    if delta < -SPREAD_DRIFT_TOL:

        extras["note"] = (f"realized {realized_net:.2f} decayed {delta:+.2f} vs entry but still "
                          f"≥ floor {MIN_NET_SPREAD_ANN:.1f} — edge intact")
    return True, [], extras

def audit_pairs(pairs, naked, equity=None, n_pairs=None):
    ""
    rows = []
    for p in pairs:
        coin = p["coin"]
        lv, sv = p["long"].get("venue"), p["short"].get("venue")
        notl = _num(p["long"].get("notional_usd"))
        nots = _num(p["short"].get("notional_usd"))
        notional = max([x for x in (notl, nots) if x is not None], default=None)
        entry_net, _g, _f = entry_net_spread(p)

        c1, r1 = check_delta_neutral(p)
        c2, r2 = check_funding_sign(p)
        c3, r3 = check_sizing(p, equity=equity, n_pairs=n_pairs)
        c4, r4, extra4 = check_realized_vs_predicted(p)

        checks = {"delta_neutral": c1, "funding_sign": c2, "sizing": c3, "realized_vs_pred": c4}
        all_reasons = []
        for name, ok, reasons in (("delta_neutral", c1, r1), ("funding_sign", c2, r2),
                                  ("sizing", c3, r3), ("realized_vs_pred", c4, r4)):
            if ok is False:
                all_reasons.extend(f"[{name}] {x}" for x in reasons)

        any_flag = any(v is False for v in checks.values())
        any_na = any(v is None for v in checks.values())
        verdict = "FLAG" if any_flag else ("PASS*" if any_na else "PASS")

        rows.append({
            "coin": coin,
            "long_venue": lv, "short_venue": sv,
            "notional_usd": notional,
            "entry_spread_ann": entry_net,
            "realized_spread_ann": extra4.get("realized_net"),
            "delta": extra4.get("delta"),
            "checks": checks,
            "verdict": verdict,
            "reasons": all_reasons,
            "note": extra4.get("note"),
        })

    naked_rows = []
    for n in naked:
        naked_rows.append({
            "coin": n["coin"], "side": n["side"], "venue": n.get("venue"),
            "verdict": "FLAG",
            "reasons": [f"[delta_neutral] NAKED {n['side']} leg on {n.get('venue')} — "
                        f"no matching opposite-venue leg (UNPAIRED directional risk)"],
        })

    n_pass = sum(1 for r in rows if r["verdict"].startswith("PASS"))
    n_flag = sum(1 for r in rows if r["verdict"] == "FLAG") + len(naked_rows)
    summary = {"pairs": len(rows), "naked": len(naked_rows),
               "pass": n_pass, "flag": n_flag}
    return {"rows": rows, "naked": naked_rows, "summary": summary}

def audit_fills(fills, equity=None, n_pairs=None):
    ""
    pairs, naked = pair_fills(fills)
    return audit_pairs(pairs, naked, equity=equity, n_pairs=n_pairs)

def live_fills(book_path=None):
    ""
    import state
    bp = book_path or getattr(carry, "BOOK_PATH", None)
    store = state.BookStore(bp)
    store.load()
    held = store.held() if hasattr(store, "held") else (store.book or {})

    live_pos = carry.live_positions()
    fills = []
    for coin, rec in held.items():
        lv, sv = rec.get("long_venue"), rec.get("short_venue")
        leg_notional = rec.get("leg_notional")
        entry_ts = rec.get("entry_ts")

        for side, venue, fill_px in (("LONG", lv, rec.get("long_fill_px")),
                                     ("SHORT", sv, rec.get("short_fill_px"))):
            if venue not in VENUES:
                continue
            f = carry._funding_one(VENUES[venue], coin)
            pos = carry._find_pos(live_pos.get(venue) or {}, coin)
            szi = None
            if isinstance(pos, dict):
                try:
                    szi = float(pos.get("szi"))
                except (TypeError, ValueError):
                    szi = None
            fills.append({
                "venue": venue, "coin": coin, "side": side,
                "notional_usd": leg_notional, "entry_ts": entry_ts,
                "entry_funding_ann": f, "szi": szi,
                "entry_net": rec.get("entry_spread_pct"),
            })

    equity = None
    try:
        eqmap = carry.live_equity() if hasattr(carry, "live_equity") else None
        if isinstance(eqmap, dict):
            vals = [float(v) for v in eqmap.values() if isinstance(v, (int, float))]
            equity = max(vals) if vals else None
    except Exception:
        equity = None
    return fills, equity, (len(held) or None)

def _fmt(x, nd=0):
    if x is None:
        return "—"
    if isinstance(x, float):
        return f"{x:,.{nd}f}"
    return str(x)

def render_table(report):
    ""
    rows = report["rows"]
    naked = report["naked"]
    out = []
    out.append("| coin | long_v | short_v | notional$ | entry%/yr | realized%/yr | Δ%/yr | verdict | reason |")
    out.append("|------|--------|---------|-----------|-----------|--------------|-------|---------|--------|")
    for r in rows:
        reason = "; ".join(r["reasons"]) if r["reasons"] else (r.get("note") or "")
        out.append("| {coin} | {lv} | {sv} | {notl} | {en} | {rn} | {d} | {v} | {reason} |".format(
            coin=r["coin"], lv=r["long_venue"] or "—", sv=r["short_venue"] or "—",
            notl=_fmt(r["notional_usd"]),
            en=_fmt(r["entry_spread_ann"], 2), rn=_fmt(r["realized_spread_ann"], 2),
            d=_fmt(r["delta"], 2), v=r["verdict"], reason=reason or ""))
    for n in naked:
        out.append("| {coin} | {sideinfo} | NAKED | — | — | — | — | FLAG | {reason} |".format(
            coin=n["coin"],
            sideinfo=(f"{n['side']}@{n['venue']}"),
            reason="; ".join(n["reasons"])))
    s = report["summary"]
    out.append("")
    out.append(f"pairs={s['pairs']} naked={s['naked']} PASS={s['pass']} FLAG={s['flag']}")
    if s["flag"]:
        out.append("")
        out.append("🚨 FLAGS:")
        for r in rows:
            if r["verdict"] == "FLAG":
                for why in r["reasons"]:
                    out.append(f"  • {r['coin']}: {why}")
        for n in naked:
            for why in n["reasons"]:
                out.append(f"  • {n['coin']}: {why}")
    return "\n".join(out)

def _main(argv=None):
    ap = argparse.ArgumentParser(description="carry_bot per-trade strategy-conformance auditor (READ-ONLY).")
    ap.add_argument("--fills-json", help="path to a JSON file: a list of leg-fill dicts (offline audit).")
    ap.add_argument("--book-path", help="override carry BOOK_PATH for the live read.")
    ap.add_argument("--equity", type=float, help="account equity for the sizing check (live read if omitted).")
    ap.add_argument("--n-pairs", type=int, help="number of pairs in the book (book size if omitted).")
    ap.add_argument("--json", action="store_true", help="emit the raw report as JSON instead of a table.")
    ap.add_argument("--selftest", action="store_true", help="run the offline mock-fill tests and exit.")
    args = ap.parse_args(argv)

    if args.selftest:
        return _selftest()

    if args.fills_json:
        with open(args.fills_json) as fh:
            fills = json.load(fh)
        report = audit_fills(fills, equity=args.equity, n_pairs=args.n_pairs)
    else:

        fills, equity, n_pairs = live_fills(book_path=args.book_path)
        report = audit_fills(fills, equity=args.equity or equity,
                             n_pairs=args.n_pairs or n_pairs)

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(render_table(report))

    return 1 if report["summary"]["flag"] else 0

def _mk_leg(venue, coin, side, notional, ts, funding_ann, **kw):
    d = {"venue": venue, "coin": coin, "side": side, "notional_usd": notional,
         "entry_ts": ts, "entry_funding_ann": funding_ann}
    d.update(kw)
    return d

def _selftest():
    ""
    passed = 0
    total = 0

    def _assert(name, cond):
        nonlocal passed, total
        total += 1
        if cond:
            passed += 1
            print(f"  PASS  {name}")
        else:
            print(f"  FAIL  {name}")

    t0 = 1_700_000_000

    good = [
        _mk_leg("HL", "BTC", "LONG", 10_000, t0, 1.0,
                oi_usd=1_000_000, equity_usd=100_000, n_pairs=1,
                realized_funding_usd=-24.66, hold_secs=90 * 86400),
        _mk_leg("Pacifica", "BTC", "SHORT", 10_000, t0, 9.0,
                oi_usd=1_000_000, equity_usd=100_000, n_pairs=1,
                realized_funding_usd=+221.92, hold_secs=90 * 86400),
    ]
    rep = audit_fills(good)
    row = rep["rows"][0]

    _assert("conforming pair → PASS",
            rep["summary"]["flag"] == 0 and row["verdict"].startswith("PASS")
            and row["checks"]["delta_neutral"] and row["checks"]["funding_sign"])

    naked = [_mk_leg("HL", "ETH", "LONG", 10_000, t0, 2.0)]
    rep = audit_fills(naked)
    _assert("naked (unpaired) leg → FLAG",
            rep["summary"]["flag"] == 1 and len(rep["naked"]) == 1
            and rep["naked"][0]["verdict"] == "FLAG")

    inv = [
        _mk_leg("HL", "SOL", "LONG", 10_000, t0, 9.0),
        _mk_leg("Pacifica", "SOL", "SHORT", 10_000, t0, 1.0),
    ]
    rep = audit_fills(inv)
    row = rep["rows"][0]
    _assert("inverted funding sign → FLAG",
            row["verdict"] == "FLAG" and row["checks"]["funding_sign"] is False)

    over = [
        _mk_leg("HL", "BNB", "LONG", 80_000, t0, 1.0,
                oi_usd=200_000, equity_usd=100_000, n_pairs=1),
        _mk_leg("Pacifica", "BNB", "SHORT", 80_000, t0, 9.0,
                oi_usd=200_000, equity_usd=100_000, n_pairs=1),
    ]
    rep = audit_fills(over)
    row = rep["rows"][0]
    _assert("oversize leg (OI cap) → FLAG",
            row["verdict"] == "FLAG" and row["checks"]["sizing"] is False)

    over_b = [
        _mk_leg("HL", "XRP", "LONG", 200_000, t0, 1.0,
                oi_usd=100_000_000, equity_usd=10_000, n_pairs=1),
        _mk_leg("Pacifica", "XRP", "SHORT", 200_000, t0, 9.0,
                oi_usd=100_000_000, equity_usd=10_000, n_pairs=1),
    ]
    rep = audit_fills(over_b)
    _assert("oversize leg (basis-tail-budget) → FLAG",
            rep["rows"][0]["checks"]["sizing"] is False)

    collapse = [
        _mk_leg("HL", "DOGE", "LONG", 10_000, t0, 1.0,
                realized_funding_usd=-5.0, hold_secs=90 * 86400),
        _mk_leg("Pacifica", "DOGE", "SHORT", 10_000, t0, 9.0,
                realized_funding_usd=+8.0, hold_secs=90 * 86400),
    ]
    rep = audit_fills(collapse)
    row = rep["rows"][0]
    _assert("spread collapse (realized « entry, below floor) → FLAG",
            row["verdict"] == "FLAG" and row["checks"]["realized_vs_pred"] is False)

    same = [
        _mk_leg("HL", "AVAX", "LONG", 10_000, t0, 1.0),
        _mk_leg("HL", "AVAX", "SHORT", 10_000, t0, 9.0),
    ]

    rep = audit_fills(same)
    _assert("same-venue 'pair' → FLAG (naked, not cross-DEX)",
            rep["summary"]["flag"] >= 1)

    imbal = [
        _mk_leg("HL", "LINK", "LONG", 10_000, t0, 1.0),
        _mk_leg("Pacifica", "LINK", "SHORT", 30_000, t0, 9.0),
    ]
    rep = audit_fills(imbal)
    row = rep["rows"][0]
    _assert("notional imbalance → FLAG",
            row["verdict"] == "FLAG" and row["checks"]["delta_neutral"] is False)

    print(f"\n{passed}/{total} self-test cases passed.")

    print("\nSAMPLE CONFORMANCE TABLE (mock fills):\n")
    sample = good + naked + inv + over + collapse
    print(render_table(audit_fills(sample, equity=None, n_pairs=None)))
    return 0 if passed == total else 1

if __name__ == "__main__":
    sys.exit(_main())
