"""Trading Terminal — endpoints de datos (gratuito para usuarios registrados).

    GET /api/terminal/bars/{symbol}?tf=15m[&force=1]  → BarsResponse (types.ts)
    GET /api/terminal/search?q=oro[&cls=metales]       → [Instrument]
    GET /api/terminal/quotes?symbols=XAUUSD,NAS100      → {quotes: [...]}
    GET /api/terminal/catalog                           → catálogo agrupado por clase

Auth: token de servicio del Aula con scope 'terminal' (cualquier usuario con
sesión) o 'quant' (aula.require_terminal). Límite propio POR USUARIO (sub del
token, no por token: renovar el token no da más cupo), TERMINAL_RATE_PER_MIN
(240) con ráfaga TERMINAL_RATE_BURST (60); el límite global por token del resto
del API no se aplica a estas rutas.

Marca blanca: ninguna respuesta lleva el nombre ni los símbolos de la fuente, ni
textos de retraso. Los errores salen genéricos (el detalle se queda en el log).
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from profitlab import terminal_data as td

from . import hardening
from .aula import require_terminal
from .safety import white_label

PREFIX = "/api/terminal"

_limiter = hardening.RateLimiter(float(os.environ.get("TERMINAL_RATE_PER_MIN", "240")),
                                 int(os.environ.get("TERMINAL_RATE_BURST", "60")))


def _too_many(wait: float) -> HTTPException:
    return HTTPException(status_code=429, detail="Demasiadas peticiones. Espera unos segundos.",
                         headers={"Retry-After": str(max(1, int(wait + 0.999)))})


def terminal_user(request: Request) -> dict:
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
    key = ("sub:" + sub) if sub else hardening.client_key(request)
    wait = _limiter.take(key)
    if wait > 0:
        raise _too_many(wait)
    return user


router = APIRouter(prefix=PREFIX, dependencies=[Depends(terminal_user)])


def _fail(e: Exception) -> HTTPException:
    if isinstance(e, ValueError):
        return HTTPException(status_code=422, detail=white_label(str(e)))
    if isinstance(e, td.UnknownSymbol):
        return HTTPException(status_code=404, detail="Símbolo no reconocido.")
    if isinstance(e, td.NoData):
        return HTTPException(status_code=404, detail=white_label(str(e)) or "Sin datos.")
    return HTTPException(status_code=502, detail="Datos no disponibles temporalmente. Reintenta en unos segundos.")


@router.get("/catalog")
def catalog():
    body = {"classes": td.catalog_grouped(), "timeframes": list(td.TIMEFRAMES)}
    # Estático y sin datos de usuario: se puede cachear en el cliente.
    return JSONResponse(body, headers={"Cache-Control": "private, max-age=3600"})


@router.get("/search")
def search(q: str = Query("", max_length=40), cls: str | None = Query(None, max_length=16)):
    try:
        return td.search(q, cls)
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from None


@router.get("/bars/{symbol}")
def bars(symbol: str, tf: str = Query("15m", max_length=4), force: bool = Query(False)):
    s = (symbol or "").upper().strip()
    if not hardening.TICKER_RE.match(s):
        raise HTTPException(status_code=400, detail="Símbolo no válido.")
    try:
        return td.get_bars(s, tf, force=force)
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from None


@router.get("/quotes")
def quotes(symbols: str = Query(..., max_length=800)):
    try:
        syms = td.parse_symbols(symbols)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    try:
        return {"quotes": td.get_quotes(syms)}
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from None
