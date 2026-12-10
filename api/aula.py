"""Access control via the Profit Lab Aula Virtual.

The dashboard reuses the Aula accounts (same email + password) and gates access
by a coupon or a payment, handled by the Aula PHP API against its own MySQL.

Why auth is done *locally* here: SiteGround's anti-bot protection answers
server-to-server calls from Render with a 202 JavaScript challenge (not JSON),
so this backend cannot reliably call the Aula API. Instead it validates the
Aula JWT locally with the shared secret (HS256) — no HTTP to SiteGround — which
proves the caller is a signed-in Aula user. The coupon/payment paywall travels
signed inside a short-lived SERVICE token that the Aula mints only for users
holding the product (GET /access/token?product=quant, called by the browser,
which passes the anti-bot). Plain session tokens are honored ONLY when the Aula
API answers (HTTP 200) has_access=true; if that call fails the request is
denied (fail closed). There is no longer any bypass for session tokens.

Env:
    JWT_SECRET       the Aula's jwt_secret (from its config.php) — enables the
                     reliable local token validation. Strongly recommended.
    AULA_API_BASE    default https://profitlab-academy.com/aulavirtual/api
    AULA_CACHE_TTL   seconds to cache a definitive remote answer per token (default 60)
    AULA_ERROR_CACHE_TTL  seconds to cache a FAILED remote call (default 5). A
                     failure is always a denial; the short cache only avoids
                     hammering SiteGround while it answers the captcha.
    AULA_TIMEOUT     HTTP timeout to the Aula API (default 6s)
    AULA_ALLOW_SESSION_TOKENS  RETIRADO: ya no tiene efecto (antes dejaba pasar
                     cualquier JWT de sesión si el Aula no respondía). Si sigue
                     definido se registra un aviso al arrancar; quítalo de Render.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time

import requests
from fastapi import Header, HTTPException

JWT_SECRET = os.environ.get("JWT_SECRET", "")
# Producto del Aula que este servicio sirve (scope exigido en el token de servicio).
PRODUCT = "quant"
# Trading Terminal (gratuito para usuarios registrados): token con scope
# 'terminal' (lo emite el Aula a cualquier usuario con sesión) o 'quant'.
TERMINAL_SCOPES = ("terminal", PRODUCT)
# Evaluador de alertas del Trading Terminal (cron del Aula, servidor a servidor):
# token de servicio con este scope y nada más. No lo emite /access/token (solo
# lo firma el cron con el jwt_secret) y no abre Quant ni el resto del terminal.
ALERTS_SCOPE = "terminal_alerts"
AULA_API_BASE = os.environ.get(
    "AULA_API_BASE", "https://profitlab-academy.com/aulavirtual/api"
).rstrip("/")
_TTL = float(os.environ.get("AULA_CACHE_TTL", "60"))
# Un fallo de la consulta remota (captcha, caída, JSON raro) se cachea muy poco:
# nunca concede acceso, pero tampoco debe "pegarse" más que unos segundos.
_ERR_TTL = min(_TTL, float(os.environ.get("AULA_ERROR_CACHE_TTL", "5")))
_CACHE_MAX = 5000
_TIMEOUT = float(os.environ.get("AULA_TIMEOUT", "6"))
_UA = os.environ.get(
    "AULA_USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36 ProfitLabQuant/1.0",
)

_cache: dict[str, tuple[float, dict]] = {}
_log = logging.getLogger("profitlab.aula")

_NO_ACCESS = "Acceso no activo. Canjea un cupón o adquiere el acceso."
_EXPIRED = "Tu acceso ha vencido. Renueva tu acceso para seguir usando el producto."


# ── local JWT validation (HS256, matches the Aula's jwt_encode) ──────────────
def _b64url_decode(seg: str) -> bytes:
    return base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4))


def verify_jwt(token: str) -> dict | None:
    """Validate the Aula JWT locally with JWT_SECRET. Returns the payload
    (sub/iat/exp) if the signature and expiry are valid, else None. Needs
    JWT_SECRET to be set to the same value as the Aula's config jwt_secret."""
    if not JWT_SECRET:
        return None
    try:
        h, p, s = token.split(".")
        sig = hmac.new(JWT_SECRET.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
        expected = base64.urlsafe_b64encode(sig).rstrip(b"=").decode()
        if not hmac.compare_digest(expected, s):
            return None
        payload = json.loads(_b64url_decode(p))
        if float(payload.get("exp", 0)) < time.time():
            return None
        return payload
    except Exception:
        return None


# ── best-effort remote access check (may be blocked by SiteGround anti-bot) ──
def _cache_key(token: str) -> str:
    # No guardamos el JWT en claro en memoria: basta su hash.
    return hashlib.sha256(token.encode()).hexdigest()


def _remember(key: str, now: float, dec: dict) -> dict:
    if len(_cache) > _CACHE_MAX:   # acotada (un token por sesión/usuario)
        _cache.clear()
    _cache[key] = (now, dec)
    return dec


def resolve_access(token: str) -> dict:
    """Ask the Aula whether the token's user has quant access. Best-effort:
    may be blocked (202 challenge) → returns an `error`. Only an HTTP 200 with a
    JSON object carrying `has_access` is a definitive answer; anything else is an
    `error`, which the gate treats as a DENIAL. Definitive answers are cached
    `_TTL` s per token; errors only `_ERR_TTL` s."""
    now = time.time()
    key = _cache_key(token)
    hit = _cache.get(key)
    if hit and now - hit[0] < (_ERR_TTL if hit[1].get("error") else _TTL):
        return hit[1]

    url = f"{AULA_API_BASE}/quant/me"
    try:
        r = requests.get(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "User-Agent": _UA},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as e:
        return _remember(key, now, {"authenticated": False, "has_access": False, "user": None,
                                    "error": "aula_unreachable", "detail": f"{url}: {e}"})

    if r.status_code == 401:
        return _remember(key, now, {"authenticated": False, "has_access": False, "user": None,
                                    "error": None})
    if r.status_code != 200:
        # 202 = desafío anti-bot de SiteGround; otro código = fallo. Nunca es un "sí".
        return _remember(key, now, {"authenticated": False, "has_access": False, "user": None,
                                    "error": "aula_error",
                                    "detail": f"HTTP {r.status_code} from {url}: {r.text[:160]}"})

    try:
        d = r.json()
    except ValueError:
        d = None
    if not isinstance(d, dict) or "has_access" not in d:
        return _remember(key, now, {"authenticated": False, "has_access": False, "user": None,
                                    "error": "aula_badjson",
                                    "detail": f"Respuesta no válida de {url} (HTTP 200): {r.text[:120]!r}"})

    return _remember(key, now, {"authenticated": True, "has_access": d.get("has_access") is True,
                                "user": d.get("user"), "access_until": d.get("access_until"),
                                "error": None})


def _token(authorization: str | None) -> str | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    return authorization.split(" ", 1)[1].strip() or None


def _demo_mode() -> bool:
    # Nunca en producción: en Render (RENDER=true) o con PROFITLAB_ENV=production
    # se ignora aunque alguien active PROFITLAB_DEMO por error (abriría la API).
    if os.environ.get("RENDER") or os.environ.get("PROFITLAB_ENV", "").lower() == "production":
        return False
    return os.environ.get("PROFITLAB_DEMO", "").strip().lower() in ("1", "true", "yes", "on")


def _warn_retired_session_flag() -> None:
    # AULA_ALLOW_SESSION_TOKENS abría el API a CUALQUIER usuario con sesión cuando
    # el Aula no respondía (alumnos con el acceso vencido seguían entrando). Se ha
    # retirado: si sigue definido en el entorno, solo avisamos de que no hace nada.
    if os.environ.get("AULA_ALLOW_SESSION_TOKENS", "").strip():
        _log.warning("AULA_ALLOW_SESSION_TOKENS ya no tiene efecto: un JWT de sesión solo "
                     "pasa si el Aula confirma has_access. Quita la variable del entorno.")


_warn_retired_session_flag()


def _svc_until_passed(payload: dict) -> bool:
    """Claim `until` del token de servicio: fin del acceso (epoch s) o null si es
    vitalicio. Si viene y ya pasó → vencido. Un valor ilegible cuenta como vencido."""
    until = payload.get("until")
    if until is None:
        return False
    try:
        return float(until) <= time.time()
    except (TypeError, ValueError):
        return True


def require_access(authorization: str = Header(None)):
    """Gate for data endpoints (scope 'quant'). Ver `check_access`."""
    return check_access(authorization, (PRODUCT,))


def require_terminal(authorization: str = Header(None)):
    """Gate del Trading Terminal: token de servicio con scope 'terminal' o 'quant'.
    La vía heredada (JWT de sesión) se comporta exactamente igual que en Quant:
    solo pasa si el Aula confirma acceso a Quant; si no responde, 403."""
    return check_access(authorization, TERMINAL_SCOPES)


def require_alerts_service(authorization: str = Header(None)):
    """Gate del evaluador de alertas (cron del Aula): SOLO token de servicio
    firmado (typ=svc) con scope 'terminal_alerts'. Sin vía heredada ni modo demo:
    un JWT de sesión o un token de usuario (terminal/quant) no entran."""
    tok = _token(authorization)
    if not tok:
        raise HTTPException(status_code=401, detail="No autenticado")
    payload = verify_jwt(tok)
    if not payload:
        raise HTTPException(status_code=401, detail="Sesión inválida o expirada")
    scope = payload.get("scope") or []
    if isinstance(scope, str):
        scope = [scope]
    if payload.get("typ") != "svc" or ALERTS_SCOPE not in scope:
        raise HTTPException(status_code=403, detail="Acceso no permitido.")
    return {"id": payload.get("sub"), "role": "service"}


def check_access(authorization: str | None, scopes: tuple[str, ...]):
    """Gate for data endpoints.

    Normal path: a SERVICE token minted by the Aula at GET /access/token?product=quant
    (claims typ=svc, scope=[PRODUCT], exp ≤ 15 min, until). The Aula only issues it
    when the user holds the product, so the paywall is enforced here, server-side,
    without any server-to-server call to SiteGround (which answers a captcha).
    If the token carries `until` (end of the access) and it already passed → 403.

    Legacy path (plain session JWT, no scope): honored ONLY if the Aula API answers
    HTTP 200 with has_access=true. If that call fails (captcha, timeout, error) the
    request gets 403 — fail closed, no bypass (AULA_ALLOW_SESSION_TOKENS retirado)."""
    # Local/offline demo: skip the Aula gate entirely so the dashboard can be
    # reviewed without a login. Enable with PROFITLAB_DEMO=1 (never in prod:
    # `_demo_mode` lo ignora con RENDER o PROFITLAB_ENV=production).
    if _demo_mode():
        return {"id": "demo", "role": "admin", "name": "Demo"}

    tok = _token(authorization)
    if not tok:
        raise HTTPException(status_code=401, detail="No autenticado")

    payload = verify_jwt(tok)             # local, reliable (needs JWT_SECRET)
    if JWT_SECRET and not payload:
        # Firma de otro secreto, caducado o mal formado: ni se consulta al Aula.
        raise HTTPException(status_code=401, detail="Sesión inválida o expirada")

    if payload and payload.get("typ") == "svc":
        scope = payload.get("scope") or []
        if isinstance(scope, str):
            scope = [scope]
        if not any(sc in scope for sc in scopes):
            raise HTTPException(status_code=403, detail=_NO_ACCESS)
        if _svc_until_passed(payload):
            raise HTTPException(status_code=403, detail=_EXPIRED)
        return {"id": payload.get("sub"), "role": payload.get("role")}

    dec = resolve_access(tok)             # remote, best-effort (often blocked)

    if dec.get("error"):
        if not JWT_SECRET:
            raise HTTPException(
                status_code=503,
                detail="Configura JWT_SECRET en el backend (= jwt_secret del Aula) "
                       "para validar la sesión; el Aula no es accesible desde el servidor.")
        # Sesión válida pero sin prueba del derecho de acceso → se deniega (fail closed).
        raise HTTPException(status_code=403,
                            detail="Se requiere un token de acceso al producto. Actualiza la app.")

    if not dec.get("authenticated"):
        raise HTTPException(status_code=401, detail="Sesión inválida o expirada")

    # The Aula API gave a definitive answer: honor the coupon/payment gate.
    if dec.get("has_access") is not True:
        raise HTTPException(status_code=403, detail=_NO_ACCESS)
    return dec.get("user") or {"id": (payload or {}).get("sub"), "role": None}
