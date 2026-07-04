""
import json, os, time

def _norm_coin(sym):
    ""
    s = str(sym).upper().strip()
    for suf in ("-USDC", "-USD", "-PERP", "-USDT"):
        if s.endswith(suf):
            s = s[: -len(suf)]
            break
    if "_" in s:
        s = s.split("_")[-1]
    return s

def _signed_size(pos):
    ""
    try:
        return float((pos or {}).get("szi"))
    except (TypeError, ValueError):
        return None

SIZE_DRIFT_TOL = 0.15

class BookStore:
    ""

    REQUIRED_FIELDS = ("coin", "long_venue", "short_venue", "leg_notional", "entry_ts",
                       "entry_spread_pct", "long_fill_px", "short_fill_px",
                       "long_oid", "short_oid", "sl_oids", "status")

    def __init__(self, path):
        self.path = path
        self.book = {}

    def load(self):
        ""
        try:
            with open(self.path) as f:
                data = json.load(f)
        except FileNotFoundError:
            self.book = {}
            return self.book
        except Exception as e:
            raise RuntimeError(f"carry book-state load failed ({self.path}): "
                               f"{type(e).__name__}: {e} — refusing to start with an empty book "
                               f"(would re-OPEN the whole cross-section). Inspect/repair the file.")

        self.book = (data.get("pairs") if isinstance(data, dict) and "pairs" in data
                     else data if isinstance(data, dict) else {})
        return self.book

    def save(self):
        ""
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"updated_ts": int(time.time()), "pairs": self.book},
                      f, indent=2, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def held(self):
        ""
        return dict(self.book)

    def held_coins(self):
        ""
        return set(self.book)

    def held_view(self):
        ""
        return {c: {"long": r.get("long_venue"), "short": r.get("short_venue"),
                    "net": r.get("entry_spread_pct")}
                for c, r in self.book.items()}

    def add_pair(self, rec):
        ""
        coin = _norm_coin(rec.get("coin"))
        stored = {
            "coin": coin,
            "long_venue": rec.get("long_venue"),
            "short_venue": rec.get("short_venue"),
            "leg_notional": rec.get("leg_notional"),
            "entry_ts": rec.get("entry_ts", int(time.time())),
            "entry_spread_pct": rec.get("entry_spread_pct"),
            "long_fill_px": rec.get("long_fill_px"),
            "short_fill_px": rec.get("short_fill_px"),
            "long_oid": rec.get("long_oid"),
            "short_oid": rec.get("short_oid"),
            "sl_oids": rec.get("sl_oids") or [],
            "status": rec.get("status", "OPEN"),
        }
        self.book[coin] = stored
        self.save()
        return stored

    def remove_pair(self, coin):
        ""
        c = _norm_coin(coin)
        if c in self.book:
            del self.book[c]
            self.save()
            return True
        return False

    def update_pair(self, coin, **fields):
        ""
        c = _norm_coin(coin)
        rec = self.book.get(c)
        if rec is None:
            return None
        rec.update(fields)
        self.save()
        return rec

    def reconcile(self, live_positions_by_venue, universe=None, size_drift_tol=SIZE_DRIFT_TOL):
        ""
        live = live_positions_by_venue or {}

        live_by_venue = {}
        for venue, pos in live.items():
            cmap = {}
            for sym, p in (pos or {}).items():
                c = _norm_coin(sym)
                sz = _signed_size(p)
                if sz is not None and abs(sz) > 1e-12:
                    cmap[c] = sz
            live_by_venue[venue] = cmap

        univ = {_norm_coin(c) for c in universe} if universe else None
        carry_venues = set(live_by_venue)

        pairs_report, drop, naked = [], [], []
        counts = {"OK": 0, "SIZE_DRIFT": 0, "LEG_MISSING": 0, "FULLY_GONE": 0, "UNTRACKED": 0}

        for coin, rec in self.book.items():
            lv, sv = rec.get("long_venue"), rec.get("short_venue")
            long_sz = live_by_venue.get(lv, {}).get(coin)
            short_sz = live_by_venue.get(sv, {}).get(coin)
            long_live = long_sz is not None
            short_live = short_sz is not None

            entry = {"coin": coin, "long_venue": lv, "short_venue": sv,
                     "long_szi": long_sz, "short_szi": short_sz}

            if not long_live and not short_live:
                entry["class"] = "FULLY_GONE"
                entry["detail"] = ("both legs closed externally (no live position on either "
                                   "venue) — book entry stale, safe to drop")
                drop.append(coin)

            elif long_live != short_live:
                entry["class"] = "LEG_MISSING"
                survivor_v = lv if long_live else sv
                survivor_sz = long_sz if long_live else short_sz
                missing_v = sv if long_live else lv
                entry["detail"] = (f"NAKED directional risk — live on {survivor_v} (szi={survivor_sz}) "
                                   f"but MISSING on {missing_v}. Surface to risk.py gated unwind to "
                                   f"flatten the survivor (reconcile does NOT touch it).")
                entry["survivor_venue"] = survivor_v
                entry["missing_venue"] = missing_v
                naked.append({"coin": coin, "survivor_venue": survivor_v,
                              "survivor_szi": survivor_sz, "missing_venue": missing_v})

            else:

                long_ok = self._size_within(long_sz, rec.get("leg_notional"),
                                            rec.get("long_fill_px"), expect_sign=+1, tol=size_drift_tol)
                short_ok = self._size_within(short_sz, rec.get("leg_notional"),
                                             rec.get("short_fill_px"), expect_sign=-1, tol=size_drift_tol)

                bal_ok = self._legs_balanced(long_sz, short_sz, tol=size_drift_tol)
                if long_ok and short_ok and bal_ok:
                    entry["class"] = "OK"
                    entry["detail"] = "both legs live with ~matching signed size"
                else:
                    entry["class"] = "SIZE_DRIFT"
                    entry["detail"] = (f"both legs live but signed size diverged "
                                       f"(long_ok={long_ok} short_ok={short_ok} balanced={bal_ok}); "
                                       f"long_szi={long_sz} short_szi={short_sz} — investigate (no auto-trade)")

            counts[entry["class"]] += 1
            pairs_report.append(entry)

        booked = set(self.book)
        untracked = []
        for venue in carry_venues:
            for coin, sz in live_by_venue[venue].items():
                if coin in booked:
                    continue
                if univ is not None and coin not in univ:
                    continue
                untracked.append({"coin": coin, "venue": venue, "szi": sz})
                counts["UNTRACKED"] += 1

        return {"pairs": pairs_report, "untracked": untracked, "drop": drop,
                "naked": naked, "counts": counts}

    @staticmethod
    def _size_within(live_szi, leg_notional, fill_px, expect_sign, tol):
        ""
        if live_szi is None:
            return False

        if expect_sign > 0 and live_szi <= 0:
            return False
        if expect_sign < 0 and live_szi >= 0:
            return False
        try:
            ln = float(leg_notional)
            px = float(fill_px)
        except (TypeError, ValueError):
            return True
        if ln <= 0 or px <= 0:
            return True
        expected_sz = ln / px
        return abs(abs(live_szi) - expected_sz) <= tol * expected_sz

    @staticmethod
    def _legs_balanced(long_szi, short_szi, tol):
        ""
        try:
            a, b = abs(float(long_szi)), abs(float(short_szi))
        except (TypeError, ValueError):
            return False
        if a <= 0 or b <= 0:
            return False
        return abs(a - b) <= tol * max(a, b)
