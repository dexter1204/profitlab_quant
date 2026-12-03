"""Entregable 10 — seguridad del API Quant (pruebas de extremo a extremo con TestClient).

  · paywall en el backend: sin token 401, token de servicio sin el producto 403;
  · límite de peticiones por cliente (429 + Retry-After, con cabeceras CORS);
  · ticker de la ruta validado; cabeceras de seguridad;
  · /api/health público sin sondeo del proveedor; el sondeo exige acceso;
  · la clave de Massive no viaja en la URL;
  · /docs y /openapi.json desactivados en producción.
"""

import base64
import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from api import aula, hardening, main

SECRET = "test-secret-e10"


def _jwt(claims: dict) -> str:
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    h, p = b64({"alg": "HS256", "typ": "JWT"}), b64(claims)
    sig = hmac.new(SECRET.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest()
    return f"{h}.{p}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(aula, "JWT_SECRET", SECRET)
    monkeypatch.setattr(aula, "_demo_mode", lambda: False)
    main._CACHE.clear()
    return TestClient(main.app)


def _svc(scope=("quant",)):
    return {"Authorization": "Bearer " + _jwt({"sub": 1, "typ": "svc", "scope": list(scope), "role": "user",
                                               "iat": int(time.time()), "exp": int(time.time()) + 600})}


def test_paywall_en_el_backend(client, monkeypatch):
    assert client.get("/api/quant/stats/QQQ").status_code == 401
    r = client.get("/api/quant/stats/QQQ", headers=_svc(("noticias",)))
    assert r.status_code == 403


def test_ticker_no_valido(client):
    r = client.get("/api/vol_drift/QQQ%3Bdrop", headers=_svc())
    assert r.status_code == 400 and "no válido" in r.json()["detail"]
    r = client.get("/api/vol_drift/" + "A" * 17, headers=_svc())
    assert r.status_code == 400


def test_health_publico_no_sondea(client, monkeypatch):
    called = []
    monkeypatch.setattr(main, "_options", lambda *a, **k: called.append(1))
    r = client.get("/api/health?probe=QQQ")
    assert r.status_code == 200 and "Movido" in r.json()["probe"] and not called
    assert client.get("/api/health/probe/QQQ").status_code == 401


def test_cabeceras_de_seguridad(client):
    r = client.get("/api/health")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["Cache-Control"] == "no-store"


def test_limite_de_peticiones():
    lim = hardening.RateLimiter(per_min=60, burst=3)
    assert [lim.take("a", now=0.0) for _ in range(3)] == [0.0, 0.0, 0.0]
    assert lim.take("a", now=0.0) == pytest.approx(1.0)      # 1 ficha/s
    assert lim.take("b", now=0.0) == 0.0                      # otro cliente, otra cubeta
    assert lim.take("a", now=1.0) == 0.0                      # se recupera con el tiempo


def test_429_por_http_con_cors(client, monkeypatch):
    lim = hardening.RateLimiter(per_min=60, burst=2)
    mw = next(m for m in main.app.user_middleware if m.cls is hardening.RateLimitMiddleware)
    monkeypatch.setitem(mw.kwargs, "limiter", lim)
    main.app.middleware_stack = None                          # reconstruir con el limitador de prueba
    c = TestClient(main.app)
    h = {"Origin": "https://profitlab-academy.com"}
    codes = [c.get("/api/health/probe/QQQ", headers=h).status_code for _ in range(4)]
    assert codes[:2] == [401, 401] and codes[2:] == [429, 429]
    r = c.get("/api/health/probe/QQQ", headers=h)
    assert r.headers.get("Retry-After") and r.headers.get("access-control-allow-origin")
    assert c.get("/api/health").status_code == 200           # la salud básica no cuenta
    main.app.middleware_stack = None


def test_clave_de_massive_no_va_en_la_url(monkeypatch):
    from profitlab.data import polygon
    monkeypatch.setenv("POLYGON_API_KEY", "PK_live_abcdef123456")
    monkeypatch.delenv("POLYGON_KEY_IN_QUERY", raising=False)
    seen = {}

    class _R:
        ok = True

        def json(self):
            return {"results": []}

    class _S:
        def get(self, url, params=None, timeout=None):
            seen["url"], seen["params"] = url, params
            return _R()

    assert polygon._session().headers["Authorization"] == "Bearer PK_live_abcdef123456"
    monkeypatch.setattr(polygon, "_session", lambda: _S())
    polygon._get("/v3/snapshot/options/QQQ", {"limit": 5})
    assert "apiKey" not in (seen["params"] or {}) and "PK_live" not in seen["url"]


def test_docs_desactivadas_en_produccion(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.delenv("PROFITLAB_DOCS", raising=False)
    assert hardening.docs_enabled() is False
    monkeypatch.setenv("PROFITLAB_DOCS", "1")
    assert hardening.docs_enabled() is True
    monkeypatch.delenv("RENDER")
    monkeypatch.delenv("PROFITLAB_DOCS")
    assert hardening.docs_enabled() is True
