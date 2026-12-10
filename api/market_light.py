"""Market Data Light — endpoints (panel de los activos que se operan a diario).

    GET /api/market-light/overview                       → resumen (tiles + rendimientos oficiales)
    GET /api/market-light/bonds                          → curva oficial del Tesoro, 2Y/10Y/30Y, diferenciales
    GET /api/market-light/gold                           → oro + relación con DXY y 10Y
    GET /api/market-light/oil                            → WTI, Brent y diferencial Brent − WTI
    GET /api/market-light/indices                        → NAS100, US30, SPX500
    GET /api/market-light/crypto                         → BTCUSD
    GET /api/market-light/correlations?window=60&tf=1D&method=pearson[&symbols=XAUUSD,DXY,…]

Auth: el mismo esquema que el Trading Terminal (aula.require_terminal: token
de servicio del Aula con scope 'terminal' o 'quant'). Límite propio POR USUARIO
(sub del token): MARKET_LIGHT_RATE_PER_MIN (120) con ráfaga MARKET_LIGHT_RATE_BURST
(40). Además rige el límite global del API (main.py) por token.

Caché en servidor «stale-while-revalidate»: cada respuesta se calcula una vez
y se comparte entre usuarios (no lleva datos personales). Dentro del TTL se
sirve tal cual; pasado el TTL se sirve la copia y se recalcula en segundo plano
(una sola vez); muy vieja (> MAX_STALE_FACTOR × TTL) se recalcula en la petición.
El cuerpo JSON se serializa y se comprime (gzip) UNA vez por cálculo; con
If-None-Match coincidente responde 304.

Marca blanca: ninguna respuesta nombra a la fuente comercial de datos ni habla
de retraso. La única fuente citada es la oficial (Tesoro de EE. UU.).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from profitlab import market_light as ml

from . import hardening
from .aula import require_terminal

PREFIX = "/api/market-light"
log = logging.getLogger("profitlab.market_light.api")

_limiter = hardening.RateLimiter(float(os.environ.get("MARKET_LIGHT_RATE_PER_MIN", "120")),
                                 int(os.environ.get("MARKET_LIGHT_RATE_BURST", "40")))


def _too_many(wait: float) -> HTTPException:
    return HTTPException(status_code=429, detail="Demasiadas peticiones. Espera unos segundos.",
                         headers={"Retry-After": str(max(1, int(wait + 0.999)))})


def market_light_user(request: Request) -> dict:
    """Dependencia: autentica (scope terminal|quant) y aplica el límite por usuario.
    Los intentos sin credencial válida cuentan contra la IP/token del cliente."""
    try:
        user = require_terminal(authorization=request.headers.get("authorization"))
    except HTTPException:
        wait = _limiter.take("anon:" + hardening.client_key(request))
        if wait > 0:
            raise _too_many(wait) from None
        raise
    sub = str((user or {}).get("id") or "")
    wait = _limiter.take(("sub:" + sub) if sub else hardening.client_key(request))
    if wait > 0:
        raise _too_many(wait)
    return user


router = APIRouter(prefix=PREFIX, dependencies=[Depends(market_light_user)])


# ── Serialización (JSON estricto: sin NaN/Infinity) ─────────────────────────
def clean(o):
    """Convierte a tipos JSON: floats no finitos → None, tipos de numpy → nativos."""
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if isinstance(o, (bool, np.bool_)):
        return bool(o)
    if isinstance(o, (int, np.integer)):
        return int(o)
    if isinstance(o, (float, np.floating)):
        v = float(o)
        return v if math.isfinite(v) else None
    return o


# ── Caché stale-while-revalidate ────────────────────────────────────────────
MAX_STALE_FACTOR = 10.0
CACHE_MAX = 64


@dataclass
class _Entry:
    at: float
    body: bytes
    gz: bytes
    etag: str


_CACHE: dict[str, _Entry] = {}
_KEY_LOCKS: dict[str, threading.Lock] = {}
_REFRESHING: set[str] = set()
_GUARD = threading.Lock()


def clear_cache() -> None:
    with _GUARD:
        _CACHE.clear()
        _REFRESHING.clear()


def _lock_for(key: str) -> threading.Lock:
    with _GUARD:
        return _KEY_LOCKS.setdefault(key, threading.Lock())


def _build(key: str, builder: Callable[[], dict]) -> _Entry:
    payload = clean({**builder(), "generated_at": int(time.time())})
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    e = _Entry(time.time(), body, gzip.compress(body, compresslevel=6),
               '"' + hashlib.sha1(body).hexdigest()[:20] + '"')
    with _GUARD:
        _CACHE[key] = e
        while len(_CACHE) > CACHE_MAX:
            _CACHE.pop(min(_CACHE, key=lambda k: _CACHE[k].at), None)
    return e


def _refresh_bg(key: str, builder: Callable[[], dict]) -> None:
    with _GUARD:
        if key in _REFRESHING:
            return
        _REFRESHING.add(key)

    def run():
        try:
            with _lock_for(key):
                _build(key, builder)
        except Exception as ex:  # noqa: BLE001 — se sigue sirviendo la copia anterior
            log.warning("market-light refresco %s: %s", key, type(ex).__name__)
        finally:
            with _GUARD:
                _REFRESHING.discard(key)

    threading.Thread(target=run, name=f"ml-refresh-{key}", daemon=True).start()


def cached(key: str, ttl: float, builder: Callable[[], dict], now: float | None = None) -> _Entry:
    now = time.time() if now is None else now
    e = _CACHE.get(key)
    if e is not None and now - e.at < ttl:
        return e
    if e is not None and now - e.at < ttl * MAX_STALE_FACTOR:
        _refresh_bg(key, builder)
        return e
    with _lock_for(key):                    # single-flight: el resto espera y reutiliza
        e2 = _CACHE.get(key)
        if e2 is not None and e2 is not e:
            return e2                       # otro hilo lo recalculó mientras se esperaba
        try:
            return _build(key, builder)
        except Exception as ex:  # noqa: BLE001
            log.warning("market-light %s: %s", key, type(ex).__name__)
            if e2 is not None:
                return e2                   # mejor un dato viejo (con su asof) que nada
            raise HTTPException(status_code=502,
                                detail="Datos no disponibles temporalmente. Reintenta en unos segundos.") from None


def respond(request: Request, entry: _Entry) -> Response:
    headers = {"Cache-Control": "private, max-age=15", "ETag": entry.etag, "Vary": "Accept-Encoding"}
    if request.headers.get("if-none-match") == entry.etag:
        return Response(status_code=304, headers=headers)
    if "gzip" in (request.headers.get("accept-encoding") or "").lower():
        return Response(entry.gz, media_type="application/json",
                        headers={**headers, "Content-Encoding": "gzip"})
    return Response(entry.body, media_type="application/json", headers=headers)


# ── Rutas ───────────────────────────────────────────────────────────────────
TTL = {"overview": 30.0, "bonds": 120.0, "gold": 60.0, "oil": 60.0, "indices": 60.0, "crypto": 60.0,
       "corr_1h": 120.0, "corr_1D": 600.0}


@router.get("/overview")
def overview(request: Request):
    return respond(request, cached("overview", TTL["overview"], ml.overview))


@router.get("/bonds")
def bonds(request: Request):
    return respond(request, cached("bonds", TTL["bonds"], ml.bonds))


@router.get("/gold")
def gold(request: Request):
    return respond(request, cached("gold", TTL["gold"], ml.gold))


@router.get("/oil")
def oil(request: Request):
    return respond(request, cached("oil", TTL["oil"], ml.oil))


@router.get("/indices")
def indices(request: Request):
    return respond(request, cached("indices", TTL["indices"], ml.indices))


@router.get("/crypto")
def crypto(request: Request):
    return respond(request, cached("crypto", TTL["crypto"], ml.crypto))


@router.get("/correlations")
def correlations(request: Request,
                 window: str = Query("60", max_length=4),
                 tf: str = Query("1D", max_length=3),
                 method: str = Query("pearson", max_length=10),
                 symbols: Optional[str] = Query(None, max_length=120)):
    try:
        w, t, m, syms = ml.parse_corr_params(window, tf, method, symbols)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    key = f"corr|{w}|{t}|{m}|{','.join(syms)}"
    return respond(request, cached(key, TTL[f"corr_{t}"], lambda: ml.correlations(w, t, m, syms)))
