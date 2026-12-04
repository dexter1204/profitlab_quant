"""Endurecimiento del API (Entregable 10).

  · Límite de peticiones por cliente (token de acceso o IP), en memoria, con
    cubeta de fichas: PROFITLAB_RATE_PER_MIN (120) y ráfaga PROFITLAB_RATE_BURST (40).
    Responde 429 con Retry-After. Solo /api/* (no la raíz ni la salud básica).
  · Validación del ticker de la ruta: solo [A-Z0-9 . ^ = _ -], 1–16 caracteres
    (antes iba sin validar hasta las URLs del proveedor).
  · Cabeceras: nosniff, sin referrer, sin iframes y sin caché de datos por usuario.
  · /docs, /redoc y /openapi.json desactivados en producción (PROFITLAB_DOCS=1 los activa).
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

TICKER_RE = re.compile(r"^[A-Z0-9.^=_-]{1,16}$")


def is_production() -> bool:
    return bool(os.environ.get("RENDER")) or os.environ.get("PROFITLAB_ENV", "").lower() == "production"


def docs_enabled() -> bool:
    return os.environ.get("PROFITLAB_DOCS", "").strip() == "1" or not is_production()


def valid_ticker(request: Request) -> None:
    """Dependencia de las rutas con {ticker}: rechaza lo que no es un símbolo."""
    t = request.path_params.get("ticker")
    if t is not None and not TICKER_RE.match(str(t).upper().strip()):
        raise HTTPException(status_code=400, detail="Símbolo no válido.")


class RateLimiter:
    """Cubeta de fichas por clave: `rate` fichas/min, capacidad `burst`."""

    def __init__(self, per_min: float, burst: int, max_keys: int = 20000):
        self.rate = per_min / 60.0
        self.burst = float(burst)
        self.max_keys = max_keys
        self._b: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def take(self, key: str, now: float | None = None) -> float:
        """0 si se permite; si no, segundos hasta la próxima ficha."""
        now = time.monotonic() if now is None else now
        with self._lock:
            tokens, last = self._b.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if tokens >= 1.0:
                self._b[key] = (tokens - 1.0, now)
                wait = 0.0
            else:
                self._b[key] = (tokens, now)
                wait = (1.0 - tokens) / self.rate
            if len(self._b) > self.max_keys:          # acotado: fuera las cubetas llenas (inactivas)
                for k in [k for k, (tk, _) in self._b.items() if tk >= self.burst - 1e-9][: self.max_keys // 2]:
                    self._b.pop(k, None)
            return wait


def client_key(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer ") and len(auth) > 20:
        return "t:" + hashlib.sha256(auth[7:].strip().encode()).hexdigest()[:24]
    fwd = request.headers.get("x-forwarded-for", "")
    ip = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")
    return "ip:" + ip


class RateLimitMiddleware(BaseHTTPMiddleware):
    """`skip_prefixes`: rutas con su propio límite (p. ej. /api/terminal/, por usuario)."""

    def __init__(self, app, limiter: RateLimiter, skip_prefixes: tuple = ()):
        super().__init__(app)
        self.limiter = limiter
        self.skip_prefixes = tuple(skip_prefixes)

    async def dispatch(self, request: Request, call_next):
        p = request.url.path
        if (request.method != "OPTIONS" and p.startswith("/api/") and p != "/api/health"
                and not (self.skip_prefixes and p.startswith(self.skip_prefixes))):
            wait = self.limiter.take(client_key(request))
            if wait > 0:
                return JSONResponse({"detail": "Demasiadas peticiones. Espera unos segundos."},
                                    status_code=429, headers={"Retry-After": str(max(1, int(wait + 0.999)))})
        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        if request.url.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp


def limiter_from_env() -> RateLimiter:
    return RateLimiter(float(os.environ.get("PROFITLAB_RATE_PER_MIN", "120")),
                       int(os.environ.get("PROFITLAB_RATE_BURST", "40")))
