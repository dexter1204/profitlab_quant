"""Gate de acceso cerrado por defecto (api/aula.py), probado por HTTP.

Caso real que lo motivó: alumnos con el acceso vencido seguían usando Quant
porque el cliente /quantsistem mandaba el JWT de SESIÓN y, como la consulta a
/quant/me falla desde Render (captcha de SiteGround), AULA_ALLOW_SESSION_TOKENS=1
dejaba pasar a cualquier usuario registrado. Ahora:
  · token de servicio → scope + `until` (fin del acceso) vigente;
  · token de sesión → solo si el Aula responde has_access=true; si falla, 403.
"""

import logging
import time

import pytest
import requests
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from api import aula
from tests.test_auth import SECRET, _jwt

_DOWN = {"authenticated": False, "has_access": False, "user": None, "error": "aula_unreachable"}


@pytest.fixture
def remote(monkeypatch):
    """Respuesta simulada de /quant/me (por defecto: Aula caída/captcha) y
    registro de las veces que se consulta."""
    state = {"dec": dict(_DOWN), "calls": 0}

    def fake(tok):
        state["calls"] += 1
        return state["dec"]

    monkeypatch.setattr(aula, "JWT_SECRET", SECRET)
    for var in ("PROFITLAB_DEMO", "AULA_ALLOW_SESSION_TOKENS", "RENDER", "PROFITLAB_ENV"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(aula, "resolve_access", fake)
    return state


@pytest.fixture
def client(remote):
    app = FastAPI()

    @app.get("/quant", dependencies=[Depends(aula.require_access)])
    def _quant():
        return {"ok": True}

    @app.get("/terminal", dependencies=[Depends(aula.require_terminal)])
    def _terminal():
        return {"ok": True}

    return TestClient(app)


def _h(payload=None, **kw):
    return {"Authorization": f"Bearer {_jwt(payload, **kw)}"} if payload is not None else {}


SVC = {"sub": "u1", "typ": "svc", "role": "student"}


# ── tokens de servicio ──────────────────────────────────────────────────────
def test_svc_con_scope_correcto_200(client):
    assert client.get("/quant", headers=_h({**SVC, "scope": ["quant"]})).status_code == 200


def test_svc_de_otro_producto_403(client):
    for scope in (["noticias"], ["terminal"], ["news"], []):
        r = client.get("/quant", headers=_h({**SVC, "scope": scope}))
        assert r.status_code == 403, scope


def test_svc_expirado_401(client):
    r = client.get("/quant", headers=_h({**SVC, "scope": ["quant"]}, ttl=-5))
    assert r.status_code == 401


def test_svc_con_until_pasado_403(client):
    r = client.get("/quant", headers=_h({**SVC, "scope": ["quant"], "until": int(time.time()) - 1}))
    assert r.status_code == 403
    assert "vencido" in r.json()["detail"]


def test_svc_con_until_futuro_o_vitalicio_200(client):
    for until in (int(time.time()) + 3600, None):
        r = client.get("/quant", headers=_h({**SVC, "scope": ["quant"], "until": until}))
        assert r.status_code == 200, until
    # Sin el claim (Aula anterior a `until`): vale lo que diga exp.
    assert client.get("/quant", headers=_h({**SVC, "scope": ["quant"]})).status_code == 200


def test_svc_con_until_ilegible_403(client):
    r = client.get("/quant", headers=_h({**SVC, "scope": ["quant"], "until": "mañana"}))
    assert r.status_code == 403


def test_svc_no_consulta_al_aula(client, remote):
    client.get("/quant", headers=_h({**SVC, "scope": ["quant"]}))
    assert remote["calls"] == 0


def test_require_terminal_acepta_terminal_o_quant(client):
    for scope in (["terminal"], ["quant"]):
        assert client.get("/terminal", headers=_h({**SVC, "scope": scope})).status_code == 200
    assert client.get("/terminal", headers=_h({**SVC, "scope": ["noticias"]})).status_code == 403
    past = int(time.time()) - 1
    assert client.get("/terminal", headers=_h({**SVC, "scope": ["terminal"], "until": past})).status_code == 403


# ── tokens de sesión (vía heredada) ─────────────────────────────────────────
def test_sesion_con_aula_caida_y_flag_heredado_403(client, monkeypatch):
    monkeypatch.setenv("AULA_ALLOW_SESSION_TOKENS", "1")
    for path in ("/quant", "/terminal"):
        assert client.get(path, headers=_h({"sub": "u1"})).status_code == 403


@pytest.mark.parametrize("error", ["aula_unreachable", "aula_error", "aula_badjson"])
def test_sesion_con_cualquier_fallo_remoto_403(client, remote, error):
    remote["dec"] = {**_DOWN, "error": error}
    assert client.get("/quant", headers=_h({"sub": "u1"})).status_code == 403


def test_sesion_con_has_access_false_403(client, remote):
    remote["dec"] = {"authenticated": True, "has_access": False, "user": {"id": "u1"}, "error": None}
    assert client.get("/quant", headers=_h({"sub": "u1"})).status_code == 403


def test_sesion_con_has_access_true_200(client, remote):
    remote["dec"] = {"authenticated": True, "has_access": True, "user": {"id": "u1"}, "error": None}
    assert client.get("/quant", headers=_h({"sub": "u1"})).status_code == 200


def test_sesion_rechazada_por_el_aula_401(client, remote):
    remote["dec"] = {"authenticated": False, "has_access": False, "user": None, "error": None}
    assert client.get("/quant", headers=_h({"sub": "u1"})).status_code == 401


# ── firma, formato y modo demo ──────────────────────────────────────────────
def test_token_firmado_con_otro_secreto_401_sin_consultar_al_aula(client, remote):
    remote["dec"] = {"authenticated": True, "has_access": True, "user": {"id": "u1"}, "error": None}
    for payload in ({**SVC, "scope": ["quant"]}, {"sub": "u1"}):
        r = client.get("/quant", headers=_h(payload, secret="otra-clave"))
        assert r.status_code == 401
    assert remote["calls"] == 0


def test_sin_token_o_basura_401(client):
    assert client.get("/quant").status_code == 401
    assert client.get("/quant", headers={"Authorization": "Bearer basura"}).status_code == 401
    assert client.get("/quant", headers={"Authorization": "Basic abc"}).status_code == 401


@pytest.mark.parametrize("prod_env", [("RENDER", "true"), ("PROFITLAB_ENV", "production")])
def test_modo_demo_imposible_en_produccion(client, monkeypatch, prod_env):
    monkeypatch.setenv("PROFITLAB_DEMO", "1")
    monkeypatch.setenv(*prod_env)
    assert client.get("/quant").status_code == 401
    assert client.get("/quant", headers=_h({"sub": "u1"})).status_code == 403


def test_flag_heredado_avisa_de_que_no_tiene_efecto(monkeypatch, caplog):
    monkeypatch.setenv("AULA_ALLOW_SESSION_TOKENS", "1")
    with caplog.at_level(logging.WARNING, logger="profitlab.aula"):
        aula._warn_retired_session_flag()
    assert "ya no tiene efecto" in caplog.text


# ── resolve_access: solo un 200 con JSON es respuesta definitiva ────────────
class _Resp:
    def __init__(self, status, body=None, text=""):
        self.status_code, self._body, self.text = status, body, text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


@pytest.fixture
def real_resolve(monkeypatch):
    monkeypatch.setattr(aula, "_cache", {})
    calls = {"n": 0, "resp": None}

    def fake_get(url, headers=None, timeout=None):
        calls["n"] += 1
        if isinstance(calls["resp"], Exception):
            raise calls["resp"]
        return calls["resp"]

    monkeypatch.setattr(aula.requests, "get", fake_get)
    return calls


@pytest.mark.parametrize("resp", [
    _Resp(202, None, "<html>captcha</html>"),          # desafío anti-bot de SiteGround
    _Resp(202, {"has_access": True}),                  # 202 nunca es definitivo
    _Resp(200, None, "<html>captcha</html>"),
    _Resp(200, {"authenticated": True}),               # sin has_access
    _Resp(200, ["has_access"]),
    _Resp(500, None, "error"),
    requests.ConnectionError("caído"),
])
def test_resolve_access_fallos_son_error(real_resolve, resp):
    real_resolve["resp"] = resp
    dec = aula.resolve_access("tok-x")
    assert dec["error"] and dec["has_access"] is False


def test_resolve_access_has_access_estricto(real_resolve):
    real_resolve["resp"] = _Resp(200, {"has_access": "yes", "user": {"id": "u1"}})
    assert aula.resolve_access("tok-a")["has_access"] is False
    real_resolve["resp"] = _Resp(200, {"has_access": True, "user": {"id": "u1"}})
    dec = aula.resolve_access("tok-b")
    assert dec["has_access"] is True and dec["error"] is None


def test_resolve_access_cachea_poco_los_errores(real_resolve, monkeypatch):
    real_resolve["resp"] = requests.ConnectionError("caído")
    t = [1000.0]
    monkeypatch.setattr(aula.time, "time", lambda: t[0])
    aula.resolve_access("tok-c")
    aula.resolve_access("tok-c")
    assert real_resolve["n"] == 1                      # dentro de _ERR_TTL: caché
    t[0] += aula._ERR_TTL + 0.01
    real_resolve["resp"] = _Resp(200, {"has_access": True, "user": {"id": "u1"}})
    assert aula.resolve_access("tok-c")["has_access"] is True
    assert real_resolve["n"] == 2
    assert aula._ERR_TTL <= aula._TTL
    assert "tok-c" not in aula._cache                  # la caché guarda el hash, no el JWT
