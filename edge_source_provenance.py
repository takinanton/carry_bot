""
import sys, os, re, json, time, calendar
from urllib import request as _rq

HLBT   = os.environ.get("HLBT_DIR", "/app")
XVENUE = os.path.join(HLBT, "xvenue_data")
OUR_VENUES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "our_venues.json")

def load_our_venues():
    try:
        return json.load(open(OUR_VENUES_PATH))
    except Exception:
        return None

def assert_our_venues(venues, allow_compare=False):
    ""
    reg = load_our_venues()
    if not reg:
        raise RuntimeError("our_venues.json registry missing — cannot verify venue executability")
    ours = {v.lower() for v in reg.get("crypto_perp_funded", [])}
    notours = {v.lower() for v in reg.get("NOT_OURS_comparison_only", [])} | {
        k.lower() for k in (reg.get("decommissioned_NOT_OURS") or {})}
    bad = [v for v in venues if v.lower() not in ours]
    if bad and not allow_compare:
        raise ValueError(
            f"NON-OURS venue(s) {bad} cannot be scored as a deployable edge "
            f"(ours={sorted(ours)}; comparison-only={sorted(notours)}). "
            f"Tag as comparison or drop — see our_venues.json.")
    return True

PANEL_RE     = re.compile(r'funding_panel|canonical/funding_rates')
XVENUE_RE    = re.compile(r'xvenue_data')
VENUE_API_RE = re.compile(r'api\.hyperliquid|futures\.kraken|fapi\.binance|api\.bybit|api\.pacifica|extended\.exchange')

CLAIM_RE     = re.compile(r'cross[-_ ]?venue|x[-_]?venue|multi[-_ ]?venue|HL\s*[x×]\s*[A-Za-z]|deploy[-_ ]?venue', re.I)

def classify_text(name, txt):
    srcs = set()
    if PANEL_RE.search(txt):     srcs.add("binance_panel")
    if XVENUE_RE.search(txt):    srcs.add("xvenue_files")
    if VENUE_API_RE.search(txt): srcs.add("venue_api")
    claims_xv = bool(CLAIM_RE.search(name + "\n" + txt[:1800]))
    if claims_xv and srcs == {"binance_panel"}:
        v, why = "FLAG", "claims cross/multi-venue but ONLY source is Binance funding_panel"
    elif not srcs:
        v, why = "PASS", "no funding source (not an edge-source script)"
    else:
        v, why = "PASS", ("cross-venue claim backed by per-venue source" if claims_xv
                          else "honest single-venue/labeled source")
    return dict(script=name, claims_xvenue=claims_xv, sources=sorted(srcs) or ["none"], verdict=v, why=why)

def classify_file(path):
    try:
        txt = open(path, encoding="utf-8", errors="replace").read()
    except Exception:
        return None
    return classify_text(os.path.basename(path), txt)

def static_scan():
    rows = []
    if os.path.isdir(HLBT):
        import glob as _g
        for p in sorted(_g.glob(os.path.join(HLBT, "carry_*.py"))):
            r = classify_file(p)
            if r:
                rows.append(r)
    return rows

def _get(url, data=None, timeout=12):
    hdr = {"Content-Type": "application/json"} if data is not None else {}
    req = _rq.Request(url, data=(json.dumps(data).encode() if data is not None else None), headers=hdr)
    with _rq.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def fresh_series(venue, coin):
    ""
    st = int((time.time() - 10 * 86400) * 1000)
    try:
        if venue == "hl":
            d = _get("https://api.hyperliquid.xyz/info",
                     {"type": "fundingHistory", "coin": coin, "startTime": st})
            return {int(x["time"]): float(x["fundingRate"]) for x in d}
        if venue == "kraken":
            d = _get(f"https://futures.kraken.com/derivatives/api/v4/historicalfundingrates?symbol=PF_{coin}USD")
            out = {}
            for x in d.get("rates", []):

                ts = calendar.timegm(time.strptime(x["timestamp"], "%Y-%m-%dT%H:%M:%SZ")) * 1000
                out[ts] = float(x["relativeFundingRate"])
            return out
        if venue == "binance":
            d = _get(f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={coin}USDT&limit=100&startTime={st}")
            return {int(x["fundingTime"]): float(x["fundingRate"]) for x in d}
        if venue == "bybit":
            d = _get(f"https://api.bybit.com/v5/market/funding/history?category=linear&symbol={coin}USDT&limit=100")
            return {int(x["fundingRateTimestamp"]): float(x["fundingRate"])
                    for x in d.get("result", {}).get("list", [])}
        if venue == "pacifica":
            for u in (f"https://api.pacifica.fi/api/v1/funding_rate/history?symbol={coin}",
                      f"https://api.pacifica.fi/api/v1/funding/history?symbol={coin}"):
                try:
                    d = _get(u)
                except Exception:
                    continue
                arr = d.get("data", d if isinstance(d, list) else [])
                out = {}
                for x in arr if isinstance(arr, list) else []:
                    ts = x.get("timestamp") or x.get("time") or x.get("created_at")
                    rt = x.get("funding_rate") or x.get("rate") or x.get("fundingRate")
                    if ts is None or rt is None:
                        continue
                    out[int(float(ts))] = float(rt)
                if out:
                    return out
            return None
    except Exception:
        return None
    return None

def _corr(a, b):
    n = len(a)
    if n < 4:
        return None
    ma, mb = sum(a) / n, sum(b) / n
    va = sum((x - ma) ** 2 for x in a); vb = sum((x - mb) ** 2 for x in b)
    if va <= 0 or vb <= 0:
        return None
    cov = sum((a[i] - ma) * (b[i] - mb) for i in range(n))
    return cov / (va ** 0.5 * vb ** 0.5)

def live_corr_check(venue, file_dict, coins=("ETH", "BTC")):
    ""
    pa, pb = [], []
    for c in coins:
        fr = fresh_series(venue, c)
        if not fr:
            continue
        on = file_dict.get(c) or file_dict.get(c.upper())
        if not on:
            continue
        od = {int(t): float(r) for t, r in on}
        if not od:
            continue
        okeys = sorted(od)
        for ts, rate in fr.items():
            lo = min(okeys, key=lambda k: abs(k - ts))
            if abs(lo - ts) <= 2 * 3600 * 1000:
                pa.append(rate); pb.append(od[lo])
    if len(pa) < 4:
        return dict(verdict="UNVERIFIED", n=len(pa), corr=None, sum_ratio=None,
                    note="no live overlap (API unreachable or coin/ts mismatch)")
    cr = _corr(pa, pb)
    sb = sum(pb); sr = (sum(pa) / sb) if sb else None
    if cr is None:
        return dict(verdict="UNVERIFIED", n=len(pa), corr=None, sum_ratio=sr, note="degenerate variance")
    if cr >= 0.98 and (sr is not None and 0.9 <= sr <= 1.1):
        v = "PASS"
    elif cr < 0.90:
        v = "BUG"
    else:
        v = "FLAG"
    return dict(verdict=v, n=len(pa), corr=round(cr, 4), sum_ratio=(round(sr, 3) if sr else None),
                note="file tracks live venue" if v == "PASS" else "file diverges from live venue API")

def live_scan():
    rows = []
    if not os.path.isdir(XVENUE):
        return rows
    for fn in sorted(os.listdir(XVENUE)):
        if not fn.endswith(".json"):
            continue
        venue = fn[:-5]
        if venue not in ("hl", "kraken", "binance", "bybit", "pacifica"):
            rows.append(dict(venue=venue, **{"verdict": "UNVERIFIED", "n": 0, "corr": None,
                        "sum_ratio": None, "note": "no live fetcher for this venue"}))
            continue
        try:
            fd = json.load(open(os.path.join(XVENUE, fn)))
        except Exception as e:
            rows.append(dict(venue=venue, verdict="BUG", n=0, corr=None, sum_ratio=None,
                             note=f"unreadable file: {e}")); continue
        r = live_corr_check(venue, fd); r["venue"] = venue
        rows.append(r)
    return rows

def selftest():
    cases = [
        ("liar_cross_venue.py",
         '"""cross-venue HL×Kraken carry edge."""\nPANEL="data/funding_panel"\n', "FLAG"),
        ("honest_xvenue.py",
         '"""cross-venue carry."""\nload("xvenue_data/hl.json")\n', "PASS"),
        ("honest_single.py",
         '"""delta-neutral funding harvest (single venue)."""\nPANEL="data/funding_panel"\n', "PASS"),
        ("cross_with_api.py",
         '"""cross-venue."""\nPANEL="data/funding_panel"\nrequests.get("https://api.hyperliquid.xyz/info")\n', "PASS"),
        ("notedge.py", '"""plotting helper."""\nimport pandas\n', "PASS"),
    ]
    ok = 0
    for name, txt, want in cases:
        got = classify_text(name, txt)["verdict"]
        mark = "PASS" if got == want else "FAIL"
        if got == want: ok += 1
        print(f"  {mark}  {name:24} -> {got} (want {want})")

    if load_our_venues():
        vcases = []
        try:
            assert_our_venues(["hl", "nado"]); vcases.append(("ours pair (hl×nado) -> ok", True))
        except Exception:
            vcases.append(("ours pair (hl×nado) -> ok", False))
        try:
            assert_our_venues(["hl", "binance"]); vcases.append(("hl×binance -> RAISE", False))
        except ValueError:
            vcases.append(("hl×binance -> RAISE", True))
        try:
            assert_our_venues(["kraken", "pacifica"]); vcases.append(("kraken (decom) -> RAISE", False))
        except ValueError:
            vcases.append(("kraken (decom) -> RAISE", True))
        for name, good in vcases:
            print(f"  {'PASS' if good else 'FAIL'}  {name}")
            if good: ok += 1
        total = len(cases) + len(vcases)
    else:
        total = len(cases)
    print(f"\n{ok}/{total} self-test cases passed.")
    return 0 if ok == total else 1

def main():
    if "--selftest" in sys.argv:
        return selftest()

    fails = 0
    st = static_scan()
    print("### (A) static source-claim consistency\n")
    print("| script | claims xvenue | source | verdict |")
    print("|---|---|---|---|")
    for r in st:
        print(f"| {r['script']} | {'yes' if r['claims_xvenue'] else 'no'} | {','.join(r['sources'])} | {r['verdict']} |")
        if r["verdict"] in ("FLAG", "BUG"):
            fails += 1
    if not st:
        print("| (no carry_*.py found in HLBT) | | | n/a |")

    print("\n### (B) live corr provenance (per-venue file ↔ live venue API)\n")
    print("| venue | n | corr | sum_ratio | verdict | note |")
    print("|---|---|---|---|---|---|")
    lv = live_scan()
    for r in lv:
        print(f"| {r['venue']} | {r['n']} | {r['corr']} | {r['sum_ratio']} | {r['verdict']} | {r['note']} |")
        if r["verdict"] in ("FLAG", "BUG"):
            fails += 1
    if not lv:
        print("| (no xvenue_data/*.json yet — nothing to verify) | | | | UNVERIFIED | |")

    reg = load_our_venues()
    print("\n### (C) executability — venue is a funded venue we ACTUALLY have\n")
    print("| file | class | scoreable as OUR edge? |")
    print("|---|---|---|")
    if not reg:
        print("| our_venues.json MISSING | — | FLAG |"); fails += 1
    elif os.path.isdir(XVENUE):
        ours = {v.lower() for v in reg.get("crypto_perp_funded", [])}
        noto = {v.lower() for v in reg.get("NOT_OURS_comparison_only", [])}
        other = {k.lower() for k in (reg.get("other_funded") or {})}
        decom = {k.lower() for k in (reg.get("decommissioned_NOT_OURS") or {})}
        for fn in sorted(f for f in os.listdir(XVENUE) if f.endswith(".json")):
            v = fn[:-5].split(".")[0].lower()
            if v in ours:    cls, ok = "OURS (crypto-perp funded)", "yes"
            elif v in other: cls, ok = "OURS but TradFi", "no — not crypto-perp"
            elif v in decom: cls, ok = "DECOMMISSIONED (not ours)", "NO — venue gone"
            elif v in noto:  cls, ok = "NOT-OURS (comparison-only)", "NO — reference only"
            else:            cls, ok = "unlisted/junk", "NO — not in registry"
            print(f"| {fn} | {cls} | {ok} |")
        print(f"\n_registry: ours={sorted(ours)} ; comparison-only never scored as our edge "
              f"(engines call assert_our_venues())._")

    print(f"\nGATE4: {'PASS' if fails == 0 else f'{fails} FLAG/BUG'} "
          f"(edge funding-source provenance + executability)")
    return fails

if __name__ == "__main__":
    sys.exit(main())
