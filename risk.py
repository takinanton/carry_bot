""

BASIS_BUDGET_PCT = 33.0
APPROACH_FRAC = 0.75
LIQ_BUFFER_PCT = 0.08
DELEVERAGE_FRAC = 0.50
TOPUP_FRAC_OF_NOTIONAL = 0.10

def _mid(a, b):
    return (a + b) / 2.0 if (a and b) else (a or b)

def pair_basis(mark_long, mark_short):
    ""
    mid = _mid(mark_long, mark_short)
    if not mid:
        return None, None
    basis = (mark_long - mark_short) / mid
    adverse = max(0.0, -basis)
    return basis, adverse

def liq_distance_pct(position, mark):
    ""
    try:
        liq = position.get("liquidationPx")
        if liq in (None, "", 0, "0"):
            return None
        liq = float(liq)
        if not mark or liq <= 0:
            return None
        return abs(mark - liq) / mark
    except Exception:
        return None

def assess(held_pairs, leverage, budget_pct=BASIS_BUDGET_PCT, equity=None):
    ""
    L = float(leverage or 0)
    eq = float(equity) if isinstance(equity, (int, float)) and equity > 0 else None
    n_pairs = max(1, len(held_pairs))

    lev_per_pair = L / n_pairs
    out_pairs, actions = [], []
    total_adverse_pct = 0.0

    for hp in held_pairs:
        coin = hp.get("coin")
        ml, ms = hp.get("mark_long"), hp.get("mark_short")
        basis, adverse = pair_basis(ml, ms)

        leg_notional = hp.get("leg_notional")
        if eq is not None and isinstance(leg_notional, (int, float)) and leg_notional > 0:
            pair_lev = float(leg_notional) / eq
        else:
            pair_lev = lev_per_pair
        mtm_dd_pct = (adverse or 0.0) * pair_lev * 100.0
        total_adverse_pct += mtm_dd_pct

        liq_l = liq_distance_pct(hp.get("pos_long") or {}, ml)
        liq_s = liq_distance_pct(hp.get("pos_short") or {}, ms)
        thin_liq = [(hp.get("long_venue"), liq_l), (hp.get("short_venue"), liq_s)]
        thin = [(v, d) for v, d in thin_liq if isinstance(d, (int, float)) and d < LIQ_BUFFER_PCT]

        verdict = {"coin": coin, "basis_pct": None if basis is None else round(basis * 100, 3),
                   "adverse_pct": round((adverse or 0) * 100, 3),
                   "mtm_drawdown_pct": round(mtm_dd_pct, 2),
                   "pair_leverage": round(pair_lev, 4),
                   "liq_dist_long": liq_l, "liq_dist_short": liq_s, "action": "HOLD"}

        if mtm_dd_pct >= budget_pct * APPROACH_FRAC:
            verdict["action"] = "DELEVERAGE_BASIS"
            actions.append({"type": "deleverage", "coin": coin,
                            "long_venue": hp.get("long_venue"), "short_venue": hp.get("short_venue"),
                            "reduce_frac": DELEVERAGE_FRAC,
                            "reason": f"basis MtM {mtm_dd_pct:.1f}% >= {budget_pct*APPROACH_FRAC:.1f}% (approach)"})
        elif thin:
            verdict["action"] = "DELEVERAGE_LIQ"
            verdict["thin_legs"] = thin
            act = {"type": "deleverage", "coin": coin,
                   "long_venue": hp.get("long_venue"), "short_venue": hp.get("short_venue"),
                   "reduce_frac": DELEVERAGE_FRAC,
                   "reason": f"liq-distance thin {thin} < buffer {LIQ_BUFFER_PCT}"}

            for v, d in thin:
                if v == "HL":
                    act.setdefault("topups", []).append(
                        {"venue": v, "coin": coin,
                         "usd": round(TOPUP_FRAC_OF_NOTIONAL * float(hp.get("leg_notional") or 0), 2)})
            actions.append(act)

        out_pairs.append(verdict)

    global_kill = total_adverse_pct >= budget_pct
    if global_kill:
        actions = [{"type": "flatten_all",
                    "reason": f"total adverse MtM {total_adverse_pct:.1f}% >= budget {budget_pct:.0f}%",
                    "pairs": [hp.get("coin") for hp in held_pairs]}]

    return {"pairs": out_pairs, "global_kill": global_kill,
            "total_adverse_pct": round(total_adverse_pct, 2),
            "budget_pct": budget_pct, "leverage": L, "actions": actions}

def execute_actions(rpc, plan, held_pairs):
    ""
    import hedger
    by_coin = {hp.get("coin"): hp for hp in held_pairs}
    results = []
    for act in plan.get("actions", []):
        if act["type"] == "flatten_all":
            for hp in held_pairs:
                results.append(hedger.close_pair(rpc, hp["coin"], hp["long_venue"], hp["short_venue"]))
        elif act["type"] == "deleverage":
            hp = by_coin.get(act["coin"], {})
            frac = act.get("reduce_frac", DELEVERAGE_FRAC)
            mode = "topup-or-reduce"

            for tu in act.get("topups", []):
                results.append({"topup": rpc._call(tu["venue"], "add_margin",
                                                   coin=tu["coin"], usd=tu["usd"])})

            for side, venue in (("long", hp.get("long_venue")), ("short", hp.get("short_venue"))):
                pos = (hp.get(f"pos_{side}") or {})
                szi = abs(float(pos.get("szi", 0) or 0))
                if szi <= 0 or not venue:
                    continue
                reduce_sz = szi * frac

                is_buy = (side == "short")
                results.append({"reduce": rpc.place_market(venue, act["coin"], is_buy, reduce_sz),
                                "side": side, "mode": mode})
    return results
