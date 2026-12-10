"""Trading Terminal — endpoints de datos (gratuito para usuarios registrados).

    GET /api/terminal/bars/{symbol}?tf=15m[&force=1]  → BarsResponse (types.ts)
        [&since=<epoch>&v=<versión>] → solo las velas con time ≥ since (y lo que
        haya cambiado desde la versión v): {…, version, delta, from, bars}.
        ETag + If-None-Match → 304 (con X-Asof: frescura del dato).
    GET /api/terminal/stream?frames=XAUUSD:1m,NAS100:15m&quotes=XAUUSD,EURUSD
        (o symbols=A,B&tf=1m) → SSE (text/event-stream) con la vela en curso y
        las cotizaciones en vivo (terminal_live.HUB: un publicador, fan-out).
    GET /api/terminal/search?q=oro[&cls=metales]       → [Instrument]
    GET /api/terminal/quotes?symbols=XAUUSD,NAS100      → {quotes: [...]}
    GET /api/terminal/catalog                           → catálogo agrupado por clase
    GET /api/terminal/snapshot?symbols=XAUUSD,NAS100&frames=XAUUSD:15m
        → instantánea para el evaluador de alertas (SOLO servicio, ver abajo)

Auth: token de servicio del Aula con scope 'terminal' (cualquier usuario con
sesión) o 'quant' (aula.require_terminal). Límite propio POR USUARIO (sub del
token, no por token: renovar el token no da más cupo), TERMINAL_RATE_PER_MIN
(240) con ráfaga TERMINAL_RATE_BURST (60); el límite global por token del resto
del API no se aplica a estas rutas.

/snapshot es servidor a servidor: lo llama el cron de alertas del Aula con un
token de servicio de scope 'terminal_alerts' (aula.require_alerts_service). Un
token de usuario (terminal/quant) no entra, y ese scope no abre nada más. Límite
propio ALERTS_RATE_PER_MIN (60) con ráfaga 20, por `sub` del token.

Marca blanca: ninguna respuesta lleva el nombre ni los símbolos de la fuente, ni
textos de retraso. Los errores salen genéricos (el detalle se queda en el log).
"""

from __future__ import annotations

import asyncio
import os
import time

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from profitlab import terminal_data as td
from profitlab import terminal_live as live

from . import hardening
from .aula import require_alerts_service, require_terminal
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


# Al arrancar el servidor: refresco de fondo + precalentamiento (hilos daemon, no
# bloquea). En los tests (TestClient sin `with`) no se arranca.
router = APIRouter(prefix=PREFIX, dependencies=[Depends(terminal_user)], on_startup=[live.start])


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
def bars(request: Request, symbol: str, tf: str = Query("15m", max_length=4), force: bool = Query(False),
         since: int | None = Query(None, ge=0, le=4_102_444_800), v: int | None = Query(None, ge=0)):
    s = (symbol or "").upper().strip()
    if not hardening.TICKER_RE.match(s):
        raise HTTPException(status_code=400, detail="Símbolo no válido.")
    try:
        r = td.bars_body(s, tf, since=since, v=v, force=force,
                         gzip_ok="gzip" in request.headers.get("accept-encoding", ""),
                         if_none_match=request.headers.get("if-none-match"))
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from None
    # X-Asof: cuándo se pidió el dato a la fuente (epoch s). Va también en el 304
    # para que el cliente sepa que su copia sigue fresca sin bajarla otra vez.
    headers = {"ETag": r["etag"], "X-Asof": str(r["asof"] or "")}
    if r["body"] is None:
        return Response(status_code=304, headers=headers)
    if r["encoding"]:
        # Ya comprimido (y reutilizado): GZipMiddleware lo deja pasar tal cual.
        headers["Content-Encoding"] = r["encoding"]
        headers["Vary"] = "Accept-Encoding"
    return Response(content=r["body"], media_type="application/json", headers=headers)


# ── Stream en vivo (SSE) ────────────────────────────────────────────────────
HEARTBEAT_S = float(os.environ.get("TERMINAL_STREAM_HEARTBEAT", "15"))
# Una conexión dura como mucho esto (y nunca más que su token): el cliente se
# reconecta con un token nuevo y así un acceso revocado no sigue abierto.
STREAM_MAX_S = float(os.environ.get("TERMINAL_STREAM_MAX_S", "600"))


def _stream_frames(symbols: str, tf: str, frames: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if frames:
        out += td.parse_frames(frames)
    if symbols:
        if not tf:
            raise ValueError("Indica la temporalidad (tf) de los símbolos")
        td.parse_tf(tf)
        out += [(sym, tf) for sym in td.parse_symbols(symbols)]
    valid: list[tuple[str, str]] = []
    for sym, t in out:
        try:
            canon = td.resolve(sym).symbol
        except td.UnknownSymbol:
            continue
        if (canon, t) not in valid:
            valid.append((canon, t))
    if len(valid) > live.MAX_FRAMES:
        raise ValueError(f"Máximo {live.MAX_FRAMES} gráficos por conexión")
    return valid


def _stream_quotes(quotes: str) -> list[str]:
    if not quotes:
        return []
    out: list[str] = []
    for sym in td.parse_symbols(quotes):
        try:
            canon = td.resolve(sym).symbol
        except td.UnknownSymbol:
            continue
        if canon not in out:
            out.append(canon)
    if len(out) > live.MAX_QUOTES:
        raise ValueError(f"Máximo {live.MAX_QUOTES} cotizaciones por conexión")
    return out


def _token_exp(request: Request) -> float | None:
    from .aula import _token, verify_jwt
    tok = _token(request.headers.get("authorization"))
    payload = verify_jwt(tok) if tok else None
    try:
        return float(payload["exp"]) if payload and payload.get("exp") else None
    except (TypeError, ValueError):
        return None


@router.get("/stream")
async def stream(request: Request, symbols: str = Query("", max_length=800), tf: str = Query("", max_length=4),
                 frames: str = Query("", max_length=800), quotes: str = Query("", max_length=800),
                 user: dict = Depends(terminal_user)):
    """SSE: eventos `bar` (velas desde la versión `base`: el cliente sustituye
    las suyas con time ≥ from), `fresh` (refrescado sin cambios), `quote`,
    `ping` (latido) y `bye` (fin: reconectar). EventSource no admite la cabecera
    Authorization: el cliente usa fetch + ReadableStream."""
    try:
        frs = _stream_frames(symbols, tf, frames)
        qs = _stream_quotes(quotes)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=white_label(str(e))) from None
    if not frs and not qs:
        raise HTTPException(status_code=422, detail="Indica al menos un símbolo.")
    uid = str((user or {}).get("id") or hardening.client_key(request))
    try:
        sub = await live.HUB.subscribe(uid, frs, qs)
    except live.Busy:
        raise _too_many(5.0) from None
    exp = _token_exp(request)
    deadline = time.time() + STREAM_MAX_S
    if exp:
        deadline = min(deadline, exp)

    async def gen():
        try:
            yield b"retry: 3000\n\n"
            while True:
                left = deadline - time.time()
                if left <= 0:
                    yield live.sse("bye", b'{"reason":"renew"}')
                    return
                try:
                    msg = await asyncio.wait_for(sub.queue.get(), timeout=min(HEARTBEAT_S, left))
                except asyncio.TimeoutError:
                    msg = live.sse("ping", td._dumps({"t": round(time.time(), 3)}))
                if sub.lost:
                    sub.lost = False
                    yield live.sse("resync", b"{}")
                yield msg
                if await request.is_disconnected():
                    return
        finally:
            live.HUB.unsubscribe(sub)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})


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


# ── Evaluador de alertas (servidor a servidor) ──────────────────────────────
_svc_limiter = hardening.RateLimiter(float(os.environ.get("ALERTS_RATE_PER_MIN", "60")), 20)


def alerts_service(request: Request) -> dict:
    """Dependencia de /snapshot: token de servicio 'terminal_alerts' + límite propio."""
    try:
        svc = require_alerts_service(authorization=request.headers.get("authorization"))
    except HTTPException:
        wait = _svc_limiter.take("anon:" + hardening.client_key(request))
        if wait > 0:
            raise _too_many(wait) from None
        raise
    wait = _svc_limiter.take("svc:" + str(svc.get("id") or ""))
    if wait > 0:
        raise _too_many(wait)
    return svc


service_router = APIRouter(prefix=PREFIX, dependencies=[Depends(alerts_service)])


@service_router.get("/snapshot")
def snapshot(symbols: str = Query(..., max_length=800), frames: str = Query("", max_length=2400)):
    try:
        syms = td.parse_symbols(symbols)
        frs = td.parse_frames(frames)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from None
    try:
        return td.snapshot(syms, frs)
    except Exception as e:  # noqa: BLE001
        raise _fail(e) from None
