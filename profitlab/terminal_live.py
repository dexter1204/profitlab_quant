"""Trading Terminal — capa EN VIVO (un único bucle por proceso).

Tres piezas encima de la caché de terminal_data (sin red en el camino de la
petición):

  · REFRESCO DE FONDO: un hilo que, cada TERMINAL_TICK_S (1 s), encarga el
    refresco de las series y cotizaciones ACTIVAS que han vencido (pedidas hace
    menos de TERMINAL_ACTIVE_S o seguidas por un stream). Así las peticiones y
    el stream encuentran el dato ya al día.
  · PRECALENTAMIENTO al arrancar: TERMINAL_WARM_SYMBOLS × TERMINAL_WARM_TFS
    (por defecto XAUUSD, NAS100, US30, SPX500, BTCUSD, EURUSD, DXY, US10Y y
    USOIL en 1m/15m/1h/1D) en un hilo aparte: NO bloquea el arranque.
    TERMINAL_WARM=0 lo desactiva.
  · HUB del stream (SSE): un único publicador por proceso. Cuando un refresco
    cambia una serie (o una cotización), calcula UNA vez el evento y lo reparte
    a todos los suscriptores de ese (símbolo, tf) — fan-out: ninguna descarga
    por cliente. Si la fuente no da tiempo real, se publica cuando la caché se
    refresca (no se inventan ticks). Cada evento lleva `asof` (cuándo se pidió
    el dato a la fuente), `upd` (cuándo cambió la caché) y `pub` (cuándo se
    publicó), además de la hora real de la última vela (`last`).

Marca blanca: los eventos solo llevan símbolos ProfitLab y números.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from profitlab import terminal_data as td

log = logging.getLogger("profitlab.terminal.live")

TICK_S = float(os.environ.get("TERMINAL_TICK_S", "1"))
DEFAULT_WARM_SYMBOLS = "XAUUSD,NAS100,US30,SPX500,BTCUSD,EURUSD,DXY,US10Y,USOIL"
DEFAULT_WARM_TFS = "1m,15m,1h,1D"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


# ════════════════════════════════════════════════════════════════════════════
# Refresco de fondo y precalentamiento
# ════════════════════════════════════════════════════════════════════════════
_started = False
_start_lock = threading.Lock()
_stop = threading.Event()
_warm_state: dict = {"done": False, "ok": 0, "failed": 0, "seconds": None}


def _refresher() -> None:
    while not _stop.wait(TICK_S):
        try:
            td.refresh_active()
        except Exception:  # noqa: BLE001 — el bucle no se cae nunca
            log.exception("terminal: bucle de refresco")


def warm_list() -> list[tuple[str, str]]:
    syms = [s.strip().upper() for s in os.environ.get("TERMINAL_WARM_SYMBOLS", DEFAULT_WARM_SYMBOLS).split(",") if s.strip()]
    tfs = [t.strip() for t in os.environ.get("TERMINAL_WARM_TFS", DEFAULT_WARM_TFS).split(",") if t.strip()]
    return [(s, t) for s in syms for t in tfs if t in td.TIMEFRAMES]


def warmup(pairs: Optional[list[tuple[str, str]]] = None) -> dict:
    """Carga en caché (símbolo, tf) de la lista; los fallos no detienen nada.
    Usa el pool de refrescos de terminal_data (concurrencia acotada)."""
    t0 = time.time()
    pairs = warm_list() if pairs is None else pairs
    ok = failed = 0
    # Primero lanza todas las descargas (single-flight, pool acotado) y luego espera.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=max(1, min(len(pairs) or 1, _env_int("TERMINAL_REFRESH_WORKERS", 4))),
                            thread_name_prefix="terminal-warm") as ex:
        for good in ex.map(lambda p: td.ensure_frame(*p), pairs):
            ok, failed = ok + bool(good), failed + (not good)
    _warm_state.update(done=True, ok=ok, failed=failed, seconds=round(time.time() - t0, 2))
    log.info("terminal: precalentadas %d series (%d sin datos) en %.1f s", ok, failed, time.time() - t0)
    return dict(_warm_state)


def start() -> None:
    """Arranca (una sola vez por proceso) el refresco de fondo y el
    precalentamiento, ambos en hilos daemon: no bloquea el arranque."""
    global _started
    with _start_lock:
        if _started:
            return
        _started = True
        _stop.clear()
    threading.Thread(target=_refresher, name="terminal-refresher", daemon=True).start()
    if os.environ.get("TERMINAL_WARM", "1").strip() not in ("0", "false", "no", "off"):
        threading.Thread(target=warmup, name="terminal-warmup", daemon=True).start()


def stop() -> None:
    global _started
    _stop.set()
    with _start_lock:
        _started = False


def status() -> dict:
    return {"started": _started, "warm": dict(_warm_state), "cache": td.stats(), "stream": HUB.stats()}


# ════════════════════════════════════════════════════════════════════════════
# Hub del stream (fan-out)
# ════════════════════════════════════════════════════════════════════════════
MAX_FRAMES = _env_int("TERMINAL_STREAM_MAX_FRAMES", 16)      # (símbolo, tf) por conexión
MAX_QUOTES = _env_int("TERMINAL_STREAM_MAX_QUOTES", 40)      # cotizaciones por conexión
PER_USER = _env_int("TERMINAL_STREAM_PER_USER", 3)           # conexiones abiertas por usuario
MAX_TOTAL = _env_int("TERMINAL_STREAM_MAX_TOTAL", 400)       # conexiones por proceso
QUEUE_MAX = 256


class Busy(Exception):
    """Límite de conexiones alcanzado (→ 429)."""


@dataclass(eq=False)
class Sub:
    id: int
    user: str
    frames: frozenset            # {(símbolo, tf)}
    quotes: frozenset            # {símbolo}
    queue: asyncio.Queue
    lost: bool = False           # se desbordó la cola: el cliente debe resincronizar
    keys: dict = field(default_factory=dict)   # clave de serie → [(símbolo, tf)]


def sse(event: str, data: bytes) -> bytes:
    return b"event: " + event.encode() + b"\ndata: " + data + b"\n\n"


class Hub:
    """Publicador único: los refrescos (hilos del pool) avisan con `on_change`;
    el bucle async calcula cada evento UNA vez y lo reparte a las colas."""

    def __init__(self) -> None:
        self.subs: dict[int, Sub] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._dirty: set = set()                 # {('series', key) | ('quote', símbolo)}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._wake: Optional[asyncio.Event] = None
        self._task: Optional[asyncio.Task] = None
        self.published: dict[tuple, tuple] = {}  # (símbolo, tf) → (versión, última vela)
        self.qpub: dict[str, tuple] = {}         # símbolo → última cotización publicada
        self._plock = threading.Lock()           # serializa el cálculo de eventos
        self.sent = 0

    # ── suscripción ───────────────────────────────────────────────────────
    async def subscribe(self, user: str, frames: list[tuple[str, str]], quotes: list[str]) -> Sub:
        loop = asyncio.get_running_loop()
        with self._lock:
            if len(self.subs) >= MAX_TOTAL:
                raise Busy("total")
            if sum(1 for s in self.subs.values() if s.user == user) >= PER_USER:
                raise Busy("usuario")
            sub = Sub(next(self._ids), user, frozenset(frames), frozenset(quotes), asyncio.Queue(QUEUE_MAX))
            for sym, tf in sub.frames:
                try:
                    sub.keys.setdefault(td.frame_key(sym, tf), []).append((sym, tf))
                except Exception:  # noqa: BLE001 — símbolo/tf inválido: se ignora
                    pass
            self.subs[sub.id] = sub
            if self._loop is not loop or self._task is None or self._task.done():
                self._loop, self._wake = loop, asyncio.Event()
                td.add_listener(self.on_change)
                self._task = loop.create_task(self._run())
        await self._hello(sub)
        return sub

    def unsubscribe(self, sub: Sub) -> None:
        with self._lock:
            self.subs.pop(sub.id, None)
            if not self.subs:
                td.remove_listener(self.on_change)
                if self._wake is not None and self._loop is not None:
                    try:
                        self._loop.call_soon_threadsafe(self._wake.set)
                    except RuntimeError:
                        pass

    def stats(self) -> dict:
        with self._lock:
            return {"connections": len(self.subs), "users": len({s.user for s in self.subs.values()}),
                    "events_sent": self.sent}

    # ── avisos de la caché (desde hilos del pool) ─────────────────────────
    def on_change(self, kind: str, key, changed: bool) -> None:
        with self._lock:
            self._dirty.add((kind, key))
            loop, wake = self._loop, self._wake
        if loop is not None and wake is not None:
            try:
                loop.call_soon_threadsafe(wake.set)
            except RuntimeError:           # bucle cerrado
                pass

    # ── eventos ───────────────────────────────────────────────────────────
    def _frame_event(self, sym: str, tf: str, initial: bool = False) -> Optional[tuple[str, bytes]]:
        """('bar' | 'fresh', JSON) para (sym, tf) o None si no hay datos.
        'bar' lleva las velas desde la última publicada (`base` = versión a la
        que se aplican); 'fresh' solo avisa de que el dato se refrescó sin cambios."""
        prev = self.published.get((sym, tf))
        if prev is None or initial:
            # Hola / primer evento: solo la última vela y la versión (el cliente
            # compara con la suya y, si no coincide, pide el delta por HTTP).
            st = td.peek_frame(sym, tf)
            if st is None or st["last"] is None:
                return None
            st = td.peek_frame(sym, tf, since=st["last"])
            base = None
        else:
            st = td.peek_frame(sym, tf, since=prev[1], v=prev[0])
            if st is None:
                return None
            base = prev[0]
        head = st["head"]
        if not initial and prev is not None and head["version"] == prev[0]:
            ev = {"symbol": sym, "tf": tf, "version": head["version"], "asof": head["asof"],
                  "last": st["last"], "upd": st["updated"], "pub": time.time()}
            return "fresh", td._dumps(ev)
        if not initial:
            self.published[(sym, tf)] = (head["version"], st["last"])
        extra = {**head, "symbol": sym, "base": base, "last": st["last"], "upd": st["updated"], "pub": time.time()}
        return "bar", td._join(extra, st["bars"])

    def _quote_event(self, sym: str) -> Optional[bytes]:
        q = td.quote_peek(sym)
        if q is None:
            return None
        sig = tuple(q.get(k) for k in ("last", "change", "high", "low", "volume", "asof"))
        if self.qpub.get(sym) == sig:
            return None
        self.qpub[sym] = sig
        return td._dumps({**q, "symbol": sym, "ts": q.get("asof"), "pub": time.time()})

    async def _hello(self, sub: Sub) -> None:
        """Al suscribirse: el estado actual de cada (símbolo, tf) y cotización."""
        def build():
            for sym, tf in sub.frames:
                if td.peek_frame(sym, tf) is None:
                    td.ensure_frame(sym, tf)              # en frío (con tope): rara vez
            with self._plock:
                return _build()

        def _build():
            out = []
            for sym, tf in sorted(sub.frames):
                ev = self._frame_event(sym, tf, initial=True)
                if ev:
                    out.append(sse(ev[0], ev[1]))
                    st = td.peek_frame(sym, tf, touch=False)
                    if st and (sym, tf) not in self.published:
                        self.published[(sym, tf)] = (st["head"]["version"], st["last"])
            for sym in sorted(sub.quotes):
                q = td.quote_peek(sym)
                if q is not None:
                    out.append(sse("quote", td._dumps({**q, "symbol": sym, "ts": q.get("asof"), "pub": time.time()})))
            return out
        try:
            for msg in await asyncio.to_thread(build):
                self._put(sub, msg)
        except Exception:  # noqa: BLE001
            log.exception("terminal stream: hola")

    def _put(self, sub: Sub, msg: bytes) -> None:
        try:
            sub.queue.put_nowait(msg)
            self.sent += 1
        except asyncio.QueueFull:
            sub.lost = True               # el cliente va lento: que resincronice por HTTP

    def _touch(self) -> None:
        """Marca como activas las series y cotizaciones seguidas por algún stream
        (el bucle de fondo las mantiene al día) — barato: solo marca tiempos."""
        with self._lock:
            subs = list(self.subs.values())
        frames = {f for s in subs for f in s.frames}
        quotes = {q for s in subs for q in s.quotes}
        for sym, tf in frames:
            try:
                key = td.frame_key(sym, tf)
            except Exception:  # noqa: BLE001
                continue
            with td._SERIES_LOCK:
                e = td._SERIES.get(key)
            if e is not None:
                e.seen = time.time()
        for sym in quotes:
            with td._QUOTES_LOCK:
                qe = td._QUOTES.get(sym)
            if qe is not None:
                qe.seen = time.time()

    def _compute(self, dirty: set) -> list[tuple[Sub, bytes]]:
        """Eventos de los cambios pendientes (en un hilo: puede serializar velas)."""
        with self._plock:
            return self._compute_locked(dirty)

    def _compute_locked(self, dirty: set) -> list[tuple[Sub, bytes]]:
        with self._lock:
            subs = list(self.subs.values())
        out: list[tuple[Sub, bytes]] = []
        series_keys = {k for kind, k in dirty if kind == "series"}
        quote_syms = {k for kind, k in dirty if kind == "quote"}
        # Las cotizaciones pueden salir de las series del gráfico: un cambio de serie
        # también puede mover la cotización de su instrumento.
        psyms = {k[1] for k in series_keys}
        frames_done: dict[tuple, Optional[tuple]] = {}
        for sub in subs:
            for key in series_keys & set(sub.keys):
                for sym, tf in sub.keys[key]:
                    if (sym, tf) not in frames_done:
                        frames_done[(sym, tf)] = self._frame_event(sym, tf)
                    ev = frames_done[(sym, tf)]
                    if ev:
                        out.append((sub, sse(ev[0], ev[1])))
        qcache: dict[str, Optional[bytes]] = {}
        for sub in subs:
            for sym in sub.quotes:
                if sym not in quote_syms and not self._quote_from(sym, psyms):
                    continue
                if sym not in qcache:
                    qcache[sym] = self._quote_event(sym)
                if qcache[sym]:
                    out.append((sub, sse("quote", qcache[sym])))
        return out

    @staticmethod
    def _quote_from(sym: str, psyms: set) -> bool:
        if not psyms:
            return False
        try:
            return td.get_provider().symbol_for(td.resolve(sym)) in psyms
        except Exception:  # noqa: BLE001
            return False

    async def _run(self) -> None:
        last_touch = 0.0
        while True:
            wake = self._wake
            try:
                await asyncio.wait_for(wake.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            wake.clear()
            with self._lock:
                if not self.subs:
                    self._task = None
                    return
                dirty, self._dirty = self._dirty, set()
            now = time.time()
            if now - last_touch >= 1.0:
                last_touch = now
                self._touch()
            if not dirty:
                continue
            try:
                for sub, msg in await asyncio.to_thread(self._compute, dirty):
                    self._put(sub, msg)
            except Exception:  # noqa: BLE001 — el publicador no se cae nunca
                log.exception("terminal stream: publicación")


HUB = Hub()
