"""Control de acceso del API (api/aula.py) y sanitizado de errores (api/safety.py)."""

import base64
import hashlib
import hmac
import json
import time

import pytest
from fastapi import HTTPException

from api import aula, safety

SECRET = "test-secret-0123456789"


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _jwt(payload: dict, secret: str = SECRET, ttl: int = 600) -> str:
    now = int(time.time())
    payload = {**payload, "iat": now, "exp": now + ttl}
    h = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    p = _b64(json.dumps(payload).encode())
    s = _b64(hmac.new(secret.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest())
    return f"{h}.{p}.{s}"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(aula, "JWT_SECRET", SECRET)
    monkeypatch.delenv("PROFITLAB_DEMO", raising=False)
    monkeypatch.delenv("AULA_ALLOW_SESSION_TOKENS", raising=False)
    # El Aula no responde desde Render (captcha): simulamos ese caso habitual.
    monkeypatch.setattr(aula, "resolve_access",
                        lambda tok: {"authenticated": False, "has_access": False,
                                     "user": None, "error": "aula_unreachable"})


def _call(token: str | None):
    return aula.require_access(authorization=f"Bearer {token}" if token else None)


def test_service_token_with_quant_scope_passes():
    user = _call(_jwt({"sub": "u1", "typ": "svc", "scope": ["quant"], "role": "student"}))
    assert user["id"] == "u1"


def test_service_token_for_other_product_is_forbidden():
    with pytest.raises(HTTPException) as e:
        _call(_jwt({"sub": "u1", "typ": "svc", "scope": ["noticias"]}))
    assert e.value.status_code == 403


def test_plain_session_token_is_denied_when_aula_unreachable():
    # Antes: cualquier sesión válida entraba (paywall solo en frontend).
    with pytest.raises(HTTPException) as e:
        _call(_jwt({"sub": "u1"}))
    assert e.value.status_code == 403


def test_transition_flag_no_longer_opens_the_api(monkeypatch):
    # AULA_ALLOW_SESSION_TOKENS=1 (activo en Render) dejaba entrar a cualquier
    # usuario registrado, incluso con el acceso vencido. Ya no tiene efecto.
    monkeypatch.setenv("AULA_ALLOW_SESSION_TOKENS", "1")
    with pytest.raises(HTTPException) as e:
        _call(_jwt({"sub": "u1"}))
    assert e.value.status_code == 403


def test_remote_answer_still_honored_for_session_tokens(monkeypatch):
    monkeypatch.setattr(aula, "resolve_access",
                        lambda tok: {"authenticated": True, "has_access": False,
                                     "user": {"id": "u1"}, "error": None})
    with pytest.raises(HTTPException) as e:
        _call(_jwt({"sub": "u1"}))
    assert e.value.status_code == 403


@pytest.mark.parametrize("token", [
    None,
    "no-es-un-jwt",
    _jwt({"sub": "u1", "typ": "svc", "scope": ["quant"]}, secret="otra-clave"),
    _jwt({"sub": "u1", "typ": "svc", "scope": ["quant"]}, ttl=-10),
])
def test_missing_forged_or_expired_tokens_are_rejected(token):
    with pytest.raises(HTTPException) as e:
        _call(token)
    assert e.value.status_code in (401, 403)


def test_scope_as_string_is_accepted():
    assert _call(_jwt({"sub": "u1", "typ": "svc", "scope": "quant"}))["id"] == "u1"


def test_safe_err_redacts_query_keys_bearer_and_env_secrets(monkeypatch):
    monkeypatch.setenv("POLYGON_API_KEY", "PK_live_abcdef123456")
    msg = ("HTTPSConnectionPool(host='api.massive.com'): Max retries exceeded with url: "
           "/v3/snapshot/options/QQQ?limit=250&apiKey=PK_live_abcdef123456 "
           "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.x.y raw PK_live_abcdef123456")
    out = safety.safe_err(RuntimeError(msg))
    assert "PK_live_abcdef123456" not in out
    assert "eyJhbGciOiJIUzI1NiJ9" not in out
    assert "apiKey=***" in out
    assert "limit=250" in out           # el resto del mensaje sigue siendo útil


def test_polygon_network_error_does_not_leak_url(monkeypatch):
    import requests
    from profitlab.data import polygon

    monkeypatch.setenv("POLYGON_API_KEY", "PK_live_abcdef123456")

    class _S:
        def get(self, url, params=None, timeout=None):
            raise requests.ConnectionError(f"{url}?apiKey={(params or {}).get('apiKey', 'PK_live_abcdef123456')}")

    monkeypatch.setattr(polygon, "_session", lambda: _S())
    with pytest.raises(RuntimeError) as e:
        polygon._get("/v3/snapshot/options/QQQ")
    assert "PK_live_abcdef123456" not in str(e.value)
    assert "apiKey" not in str(e.value)
