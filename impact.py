""

IMPACT_EDGE_FRACTION = 0.25

HOLD_DAYS = 90.0

LEG_FLOOR_USD = 200.0

def k_bps_for_net(net_ann, edge_fraction=IMPACT_EDGE_FRACTION, hold_days=HOLD_DAYS):
    ""
    try:
        net = float(net_ann)
    except (TypeError, ValueError):
        return 0.0
    if net <= 0:
        return 0.0
    edge_hold_frac = (net / 100.0) * (float(hold_days) / 365.0)
    per_leg = edge_hold_frac / 2.0
    return per_leg * float(edge_fraction) * 1e4

def _mid_from_book(bids, asks):
    ""
    if not bids or not asks:
        return None
    try:
        best_bid = float(bids[0][0])
        best_ask = float(asks[0][0])
    except (IndexError, TypeError, ValueError):
        return None
    if best_bid <= 0 or best_ask <= 0:
        return None
    return (best_bid + best_ask) / 2.0

def marketable_notional_within_kbps(levels, mid, k_bps, side):
    ""
    if not levels or not mid or mid <= 0 or k_bps <= 0:
        return 0.0

    k = k_bps / 1e4
    if side == "buy":
        limit_px = mid * (1.0 + k)
    elif side == "sell":
        limit_px = mid * (1.0 - k)
    else:
        return 0.0

    filled_base = 0.0
    filled_quote = 0.0
    for lvl in levels:
        try:
            px = float(lvl[0]); sz = float(lvl[1])
        except (IndexError, TypeError, ValueError):
            continue
        if px <= 0 or sz <= 0:
            continue

        new_base = filled_base + sz
        new_quote = filled_quote + px * sz
        vwap_full = new_quote / new_base if new_base > 0 else px
        within_full = (vwap_full <= limit_px) if side == "buy" else (vwap_full >= limit_px)
        if within_full:
            filled_base, filled_quote = new_base, new_quote
            continue

        denom = (px - limit_px) if side == "buy" else (limit_px - px)
        numer = (limit_px * filled_base - filled_quote) if side == "buy" \
            else (filled_quote - limit_px * filled_base)
        if denom <= 0:
            break
        x = numer / denom
        if x > 1e-18:
            x = min(x, sz)
            filled_base += x
            filled_quote += px * x
        break

    return filled_quote

def pair_notional_cap(long_book, short_book, net_ann,
                      edge_fraction=IMPACT_EDGE_FRACTION, hold_days=HOLD_DAYS,
                      floor=LEG_FLOOR_USD):
    ""
    k_bps = k_bps_for_net(net_ann, edge_fraction, hold_days)
    info = {"k_bps": round(k_bps, 3), "net_ann": net_ann,
            "edge_fraction": edge_fraction, "hold_days": hold_days}
    if k_bps <= 0:
        info.update(skip=True, reason=f"no edge (net_ann={net_ann}) → zero impact budget")
        return 0.0, info

    lb, la = (long_book or ([], []))
    sb, sa = (short_book or ([], []))
    mid_l = _mid_from_book(lb, la)
    mid_s = _mid_from_book(sb, sa)
    info["mid_long"], info["mid_short"] = mid_l, mid_s
    if mid_l is None or mid_s is None:
        info.update(skip=True, reason=f"book unreadable (mid_long={mid_l} mid_short={mid_s})")
        return 0.0, info

    long_cap = marketable_notional_within_kbps(la, mid_l, k_bps, side="buy")
    short_cap = marketable_notional_within_kbps(sb, mid_s, k_bps, side="sell")
    info["long_cap"], info["short_cap"] = round(long_cap, 2), round(short_cap, 2)

    cap = min(long_cap, short_cap)
    info["binding"] = "long" if long_cap <= short_cap else "short"
    if cap < floor:
        info.update(skip=True,
                    reason=(f"too thin: min(book cap)=${cap:,.0f} < floor ${floor:,.0f} within "
                            f"K={k_bps:.1f}bps (long ${long_cap:,.0f} / short ${short_cap:,.0f}) — "
                            f"entering would move mid > the funding edge; SKIP coin"))
        return 0.0, info
    info["skip"] = False
    info["cap_usd"] = round(cap, 2)
    return cap, info
