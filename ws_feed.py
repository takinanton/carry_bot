""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from typing import Optional

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

WATCHDOG_TICK_S = float(os.environ.get("CARRY_WS_WATCHDOG_TICK_S", "5.0"))

STALE_AFTER_S = float(os.environ.get("CARRY_WS_STALE_AFTER_S", "90.0"))
RECONNECT_BACKOFF_BASE_S = float(os.environ.get("CARRY_WS_RECONNECT_BASE_S", "2.0"))
RECONNECT_BACKOFF_MAX_S = float(os.environ.get("CARRY_WS_RECONNECT_MAX_S", "60.0"))

WS_WARMUP_S = float(os.environ.get("CARRY_WS_WARMUP_S", "35.0"))

def _is_hip3_key(sym: str) -> bool:
    ""
    s = str(sym).strip()
    if ":" not in s:
        return False
    dex = s.split(":", 1)[0].strip()
    return bool(dex)

def _norm_coin(sym: str) -> str:
    ""
    s = str(sym).upper().strip()
    for suf in ("-USDC", "-USD", "-PERP", "-USDT"):
        if s.endswith(suf):
            s = s[: -len(suf)]
            break
    return s

def _norm_hl_key(sym: str) -> str:
    ""
    s = str(sym).upper().strip()
    if ":" in s and _is_hip3_key(s):
        dex, name = s.split(":", 1)
        return f"{dex}:{name}"
    if "_" in s:
        dex, _, name = s.partition("_")
        if dex and name:
            return f"{dex}:{name}"
    return s

class _VenueRunner:
    ""

    def __init__(self, venue: str, build_client, kind: str):
        self.venue = venue
        self._build = build_client
        self.kind = kind
        self._client = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._force_reconnect = threading.Event()
        self._lock = threading.Lock()
        self._reconnects = 0
        self._last_funding: dict[str, float] = {}
        self._last_mark: dict[str, float] = {}
        self._last_push_ts: float = 0.0
        self._connected = False
        self._last_err: Optional[str] = None

    def get_funding(self) -> dict:
        with self._lock:
            return dict(self._last_funding)

    def get_mark(self) -> dict:
        with self._lock:
            return dict(self._last_mark)

    def age_s(self) -> Optional[float]:
        with self._lock:
            return (time.time() - self._last_push_ts) if self._last_push_ts else None

    def health(self) -> dict:
        with self._lock:
            age = (time.time() - self._last_push_ts) if self._last_push_ts else None
            return {
                "venue": self.venue,
                "connected": self._connected,
                "age_s": round(age, 1) if age is not None else None,
                "coins": len(self._last_funding),
                "reconnects": self._reconnects,
                "stale": (age is not None and age > STALE_AFTER_S),
                "last_err": self._last_err,
            }

    def _norm_key(self, k):
        ""
        return _norm_hl_key(k) if self.venue == "HL" else _norm_coin(k)

    def _merge_norm(self, raw):
        ""
        out = {}
        for k, v in (raw or {}).items():
            nk = self._norm_key(k)
            if nk in out:

                prev_is_main = ":" not in nk
                cur_is_main = ":" not in str(k).strip()
                if cur_is_main and not prev_is_main:
                    out[nk] = v

                continue
            out[nk] = v
        return out

    def _snapshot_from(self, client) -> None:
        try:
            f_raw = client.get_funding()
            m_raw = client.get_mark() if hasattr(client, "get_mark") else {}
        except Exception as e:
            with self._lock:
                self._last_err = f"snapshot:{type(e).__name__}:{e}"
            return
        f = self._merge_norm(f_raw)
        m = self._merge_norm(m_raw) if isinstance(m_raw, dict) else {}
        with self._lock:
            if f:
                self._last_funding = f
                self._last_push_ts = time.time()
            if m:
                self._last_mark = m

    def _set_connected(self, ok: bool, err: Optional[str] = None):
        with self._lock:
            self._connected = ok
            if err:
                self._last_err = err

    def _run_one_asyncio_run(self):
        ""
        client = self._build()
        self._client = client

        def _snap_loop():
            while not self._stop.is_set() and not self._force_reconnect.is_set():
                self._snapshot_from(client)
                time.sleep(1.0)
        snap = threading.Thread(target=_snap_loop, name=f"snap_{self.venue}", daemon=True)
        snap.start()
        self._set_connected(True)
        try:
            asyncio.run(client.run())
        finally:
            try:
                client.stop()
            except Exception:
                pass

    def _run_one_async_connect(self):
        ""
        async def _go():
            client = self._build()
            self._client = client
            await client.connect()
            self._set_connected(True)
            while not self._stop.is_set() and not self._force_reconnect.is_set():
                self._snapshot_from(client)
                await asyncio.sleep(1.0)
            try:
                await client.close()
            except Exception:
                pass
        asyncio.run(_go())

    def _run_one_sync_thread(self):
        ""
        client = self._build()
        self._client = client
        client.connect(with_marks=True)
        self._set_connected(True)
        try:
            while not self._stop.is_set() and not self._force_reconnect.is_set():
                self._snapshot_from(client)
                time.sleep(1.0)
        finally:
            try:
                client.close()
            except Exception:
                pass

    def _run_one(self):
        if self.kind == "asyncio_run":
            self._run_one_asyncio_run()
        elif self.kind == "async_connect":
            self._run_one_async_connect()
        elif self.kind == "sync_thread":
            self._run_one_sync_thread()
        else:
            raise ValueError(f"unknown runner kind {self.kind!r}")

    def _supervise(self):
        backoff = RECONNECT_BACKOFF_BASE_S
        while not self._stop.is_set():
            self._force_reconnect.clear()
            try:
                self._run_one()

                backoff = RECONNECT_BACKOFF_BASE_S
            except Exception as e:
                self._set_connected(False, f"{type(e).__name__}:{e}")
                _log(f"[ws_feed] {self.venue} connection error: {type(e).__name__}: {e}")
            else:
                self._set_connected(False)
            if self._stop.is_set():
                break

            with self._lock:
                self._reconnects += 1
            _log(f"[ws_feed] {self.venue} reconnecting in {backoff:.0f}s "
                 f"(reconnect #{self._reconnects})")
            self._stop.wait(backoff)
            backoff = min(RECONNECT_BACKOFF_MAX_S, backoff * 2)

    def start(self):
        self._thread = threading.Thread(target=self._supervise, name=f"ws_{self.venue}", daemon=True)
        self._thread.start()

    def force_reconnect(self, reason: str):
        _log(f"[ws_feed] 🚨 WATCHDOG: {self.venue} {reason} → forcing reconnect")
        self._force_reconnect.set()

        c = self._client
        for meth in ("stop", "close"):
            fn = getattr(c, meth, None)
            if fn is None:
                continue
            try:
                res = fn()
                if asyncio.iscoroutine(res):
                    res.close()
            except Exception:
                pass

    def stop(self):
        self._stop.set()
        self.force_reconnect("shutdown")
        if self._thread is not None:
            self._thread.join(timeout=5.0)

def _log(msg: str):
    print(msg, flush=True)

class WSFeed:
    ""

    def __init__(self, venues=("HL", "Extended", "Pacifica", "Nado")):
        self._runners: dict[str, _VenueRunner] = {}
        for v in venues:
            r = self._make_runner(v)
            if r is not None:
                self._runners[v] = r
        self._watchdog_thread: Optional[threading.Thread] = None
        self._wd_stop = threading.Event()

    @staticmethod
    def _make_runner(venue: str) -> Optional[_VenueRunner]:
        if venue == "HL":
            from clients.ws_hl import HLWSClient
            return _VenueRunner("HL", lambda: HLWSClient(), "asyncio_run")
        if venue == "Extended":
            from clients.ws_extended import WsExtended

            return _VenueRunner("Extended", lambda: WsExtended(markets=None), "async_connect")
        if venue == "Pacifica":
            from clients.ws_pacifica import PacificaWSClient
            return _VenueRunner("Pacifica", lambda: PacificaWSClient(), "async_connect")
        if venue == "Nado":
            from clients.ws_nado import WSNadoClient
            return _VenueRunner("Nado", lambda: WSNadoClient(), "sync_thread")
        _log(f"[ws_feed] unknown venue {venue!r} — no WS client; will REST-fallback")
        return None

    def venues(self) -> list:
        return list(self._runners.keys())

    def has(self, venue: str) -> bool:
        return venue in self._runners

    def start(self):
        for r in self._runners.values():
            r.start()
        self._watchdog_thread = threading.Thread(target=self._watchdog, name="ws_watchdog", daemon=True)
        self._watchdog_thread.start()
        _log(f"[ws_feed] started {len(self._runners)} WS venue runner(s): {self.venues()} "
             f"(watchdog tick {WATCHDOG_TICK_S}s, stale-after {STALE_AFTER_S}s)")

    def _watchdog(self):
        ""
        start_ts = time.time()
        while not self._wd_stop.is_set():
            self._wd_stop.wait(WATCHDOG_TICK_S)
            if self._wd_stop.is_set():
                break
            now = time.time()
            for v, r in self._runners.items():
                age = r.age_s()
                if age is None:

                    since_start = now - start_ts
                    if since_start > STALE_AFTER_S:
                        _log(f"[ws_feed] ⚠️ WATCHDOG: {v} has NO funding push "
                             f"{since_start:.0f}s after start (> {STALE_AFTER_S:.0f}s) — reconnecting")
                        r.force_reconnect("no push since start")
                    continue
                if age > STALE_AFTER_S:
                    r.force_reconnect(f"no funding push for {age:.0f}s (> {STALE_AFTER_S:.0f}s stale)")

    def wait_warmup(self, timeout: Optional[float] = None) -> dict:
        ""
        timeout = WS_WARMUP_S if timeout is None else timeout
        deadline = time.time() + timeout
        ready: dict[str, bool] = {}
        while time.time() < deadline:
            ready = {v: (r.age_s() is not None) for v, r in self._runners.items()}
            if all(ready.values()):
                break
            time.sleep(0.5)
        for v, ok in ready.items():
            _log(f"[ws_feed] warmup {v}: {'READY' if ok else 'NO-PUSH (will REST-fallback this venue)'}")
        return ready

    def get_funding(self, venue: str) -> dict:
        r = self._runners.get(venue)
        return r.get_funding() if r is not None else {}

    def get_mark(self, venue: str) -> dict:
        r = self._runners.get(venue)
        return r.get_mark() if r is not None else {}

    def is_fresh(self, venue: str) -> bool:
        ""
        r = self._runners.get(venue)
        if r is None:
            return False
        age = r.age_s()
        return age is not None and age <= STALE_AFTER_S

    def health(self) -> dict:
        return {v: r.health() for v, r in self._runners.items()}

    def stop(self):
        self._wd_stop.set()
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=3.0)
        for r in self._runners.values():
            r.stop()
        _log("[ws_feed] stopped all WS venue runners")
