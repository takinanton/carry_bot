""
import os

def _carry_consts():
    import carry
    return {
        "universe": len(carry.UNIVERSE),
        "poll_interval_sec": carry.CARRY_POLL_INTERVAL_SEC,
        "trail_n": int(os.environ.get("TRAIL_N", "6")),
        "max_req_per_min": carry.CARRY_MAX_REQ_PER_MIN,
        "min_gap_sec": carry.CARRY_MIN_GAP_SEC,
    }

def _venue_rest_fanout(venue, U):
    ""
    if venue == "Nado":
        return {
            "funding_all": 1 + U,
            "positions": 1,
            "equity": 1,
            "oi_per_leg": 1,
            "orderbook_per_leg": 1,
        }
    if venue == "HL":
        return {
            "funding_all": U + 1,
            "positions": 1,
            "equity": 1,
            "oi_per_leg": 1,
            "orderbook_per_leg": 1,
        }

    if venue == "Pacifica":
        return {
            "funding_all": U + 1,
            "positions": 1,
            "equity": 1,
            "oi_per_leg": 1,
            "orderbook_per_leg": 1,
        }

    return {
        "funding_all": 2 * U,
        "positions": 1,
        "equity": 1,
        "oi_per_leg": 1,
        "orderbook_per_leg": 1,
    }

def venue_rest_per_loop(venue, U, n_sized_pairs_on_venue):
    ""
    f = _venue_rest_fanout(venue, U)
    rest = f["funding_all"] + f["positions"] + f["equity"]
    rest += n_sized_pairs_on_venue * (f["oi_per_leg"] + f["orderbook_per_leg"])
    return rest

WS_SUPPORT = {

    "HL":       {"funding_ws": True,  "mark_ws": True,  "book_ws": False, "positions_ws": False},
    "Extended": {"funding_ws": True,  "mark_ws": True,  "book_ws": False, "positions_ws": False},
    "Pacifica": {"funding_ws": True,  "mark_ws": True,  "book_ws": False, "positions_ws": False},
    "Nado":     {"funding_ws": True,  "mark_ws": True,  "book_ws": False, "positions_ws": False},
}

def venue_rest_per_loop_ws(venue, U, n_sized_pairs_on_venue):
    ""
    ws = WS_SUPPORT.get(venue, {})
    f = _venue_rest_fanout(venue, U)
    rest = 0.0

    rest += 0.0 if ws.get("funding_ws") else f["funding_all"]

    rest += 0.0 if ws.get("positions_ws") else f["positions"]

    rest += f["equity"]

    per_leg = 0.0
    per_leg += 0.0 if ws.get("book_ws") else f["orderbook_per_leg"]
    per_leg += 0.0 if ws.get("mark_ws") else f["oi_per_leg"]
    rest += n_sized_pairs_on_venue * per_leg
    return rest

def budget_table(venues=("HL", "Extended", "Pacifica", "Nado"),
                 n_sized_pairs_on_venue=2, rl_published=None):
    ""
    c = _carry_consts()
    U = c["universe"]
    loop_min = c["poll_interval_sec"] / 60.0
    rl_published = rl_published or {}
    rows = []
    for v in venues:
        rest_loop = venue_rest_per_loop(v, U, n_sized_pairs_on_venue)
        ws_loop = venue_rest_per_loop_ws(v, U, n_sized_pairs_on_venue)
        rl_num, unit, src = rl_published.get(v, (None, "req/min", "NOT_PUBLISHED — live probe needed"))
        row = {
            "venue": v,
            "rest_per_loop": round(rest_loop, 1),
            "ws_per_loop": round(ws_loop, 1),
            "rest_per_min_avg": round(rest_loop / loop_min, 3),
            "ws_per_min_avg": round(ws_loop / loop_min, 3),
            "rl_per_min": rl_num,
            "rl_unit": unit,
            "rl_source": src,
        }
        if isinstance(rl_num, (int, float)) and rl_num > 0:
            row["headroom_rest_pct"] = round(100.0 * (1.0 - (rest_loop / loop_min) / rl_num), 2)
            row["headroom_ws_pct"] = round(100.0 * (1.0 - (ws_loop / loop_min) / rl_num), 2)
        else:
            row["headroom_rest_pct"] = None
            row["headroom_ws_pct"] = None
        rows.append(row)
    return rows

if __name__ == "__main__":
    import json
    rows = budget_table()
    print(json.dumps(rows, indent=2))
