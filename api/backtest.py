"""Trading Terminal — backtesting (motor propio sobre el historial de ProfitLab).

    POST /api/backtest/run        → ejecuta una estrategia declarativa (JSON)
    GET  /api/backtest/templates  → plantillas iniciales editables

Auth: igual que el terminal (aula.require_terminal: token de servicio con scope
'terminal' o 'quant'). Límites propios POR USUARIO (sub del token):
BACKTEST_RATE_PER_MIN (12) con ráfaga BACKTEST_RATE_BURST (4); como mucho
BACKTEST_CONCURRENCY (2) cálculos a la vez en el servidor (503 si está ocupado);
cuerpo ≤ BACKTEST_MAX_BODY (32 KB); velas ≤ BACKTEST_MAX_BARS (5000, además del
tope del motor de datos) y tiempo de cálculo ≤ BACKTEST_MAX_SECONDS (5 s).

Los precios SIEMPRE salen del motor de datos (terminal_data.get_bars): el
cliente solo envía la estrategia y la configuración. La respuesta marca el
rango real de datos usado ("data"). Marca blanca: ni nombres de proveedores ni
textos de retraso; los errores salen genéricos (white_label).
"""

from __future__ import annotations

import json
import logging
import os
import threading

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from profitlab import backtest as bt
from profitlab import terminal_data as td

from . import hardening
from .aula import require_terminal
from .safety import white_label

PREFIX = "/api/backtest"
log = logging.getLogger("profitlab.backtest")


def _env_f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


MAX_BODY = int(_env_f("BACKTEST_MAX_BODY", 32 * 1024))
MAX_BARS = int(_env_f("BACKTEST_MAX_BARS", 5000))
MAX_SECONDS = _env_f("BACKTEST_MAX_SECONDS", 5.0)
_limiter = hardening.RateLimiter(_env_f("BACKTEST_RATE_PER_MIN", 12), int(_env_f("BACKTEST_RATE_BURST", 4)))
_slots = threading.BoundedSemaphore(max(1, int(_env_f("BACKTEST_CONCURRENCY", 2))))


def _too_many(wait: float) -> HTTPException:
    return HTTPException(status_code=429, detail="Demasiados backtests seguidos. Espera unos segundos.",
                         headers={"Retry-After": str(max(1, int(wait + 0.999)))})


def backtest_user(request: Request) -> dict:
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


router = APIRouter(prefix=PREFIX, dependencies=[Depends(backtest_user)])


@router.get("/templates")
def get_templates():
    body = {"templates": bt.templates(), "timeframes": list(td.TIMEFRAMES)}
    return JSONResponse(body, headers={"Cache-Control": "private, max-age=3600"})


def _fail(e: Exception) -> HTTPException:
    if isinstance(e, bt.SpecError):
        return HTTPException(status_code=422, detail=white_label(str(e)))
    if isinstance(e, bt.BacktestLimit):
        return HTTPException(status_code=422, detail="El backtest supera el tiempo de cálculo permitido. "
                                                     "Acorta el periodo, sube de temporalidad o simplifica la estrategia.")
    if isinstance(e, td.UnknownSymbol):
        return HTTPException(status_code=404, detail="Símbolo no reconocido.")
    if isinstance(e, td.NoData):
        return HTTPException(status_code=404, detail="Sin datos para ese instrumento y temporalidad.")
    if isinstance(e, ValueError):
        return HTTPException(status_code=422, detail=white_label(str(e)))
    return HTTPException(status_code=502, detail="Datos no disponibles temporalmente. Reintenta en unos segundos.")


def _compute(req: bt.RunRequest) -> dict:
    """Velas reales del motor + backtest (en un hilo del pool)."""
    inst = td.resolve(req.symbol)
    data = td.get_bars(inst.symbol, req.tf)
    rows = data["bars"]
    partial = bool(data.get("partial"))
    if len(rows) > MAX_BARS:
        rows, partial = rows[-MAX_BARS:], True
    tf_seconds = _tf_seconds(req.tf)
    return bt.run(rows, inst.public(), req, tf_seconds, partial=partial, max_seconds=MAX_SECONDS)


def _tf_seconds(tf: str) -> int:
    n, u = (int(tf[:-1]), tf[-1]) if tf[:-1].isdigit() else (1, tf)
    return n * {"m": 60, "h": 3600, "D": 86400, "W": 7 * 86400, "M": 30 * 86400}[u]


@router.post("/run")
async def run(request: Request):
    clen = request.headers.get("content-length")
    if clen and clen.isdigit() and int(clen) > MAX_BODY:
        raise HTTPException(status_code=413, detail="Petición demasiado grande.")
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(status_code=413, detail="Petición demasiado grande.")
    try:
        raw = json.loads(body or b"null")
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=422, detail="El cuerpo debe ser JSON.") from None
    try:
        req = bt.parse_request(raw, tuple(td.TIMEFRAMES))
    except bt.SpecError as e:
        raise _fail(e) from None
    if not _slots.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="El servidor está ocupado con otros backtests. Reintenta en unos segundos.",
                            headers={"Retry-After": "5"})
    try:
        return await run_in_threadpool(_compute, req)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — el detalle no sale del servidor
        if not isinstance(e, (bt.SpecError, bt.BacktestLimit, ValueError, td.TerminalError)):
            log.warning("backtest %s %s: %s", req.symbol, req.tf, type(e).__name__)
        raise _fail(e) from None
    finally:
        _slots.release()
