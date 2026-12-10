"""Trading Terminal — instantánea para el evaluador de alertas del Aula
(td.snapshot + GET /api/terminal/snapshot, solo servicio 'terminal_alerts').
Sin red: el mismo proveedor FALSO que test_terminal_data."""

import numpy as np
import pandas as pd
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from api import aula, main
from api import terminal as tapi
from profitlab import terminal_data as td
from tests.test_terminal_data import LEAK_RE, _frame, _jwt, _svc, auth_env, fake  # noqa: F401

NY = "America/New_York"


def _wall(s: str) -> int:
    return int((pd.Timestamp(s) - td.EPOCH) // pd.Timedelta(seconds=1))


def _utc(s: str) -> float:
    return pd.Timestamp(s, tz="UTC").timestamp()


def _one_minute(n=60, start="2026-12-03 09:30"):
    stamps = pd.date_range(start, periods=n, freq="min", tz=NY)
    return _frame(stamps, 100.0 + np.arange(n) * 0.1)


def _quarter(n=4, start="2026-12-03 09:30"):
    stamps = pd.date_range(start, periods=n, freq="15min", tz=NY)
    return _frame(stamps, 200.0 + np.arange(n))


@pytest.fixture
def svc_client(fake, auth_env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(tapi, "_svc_limiter", tapi.hardening.RateLimiter(per_min=6000, burst=1000))
    return TestClient(main.app)


def _svc_h(scope=("terminal_alerts",), sub="svc:alertas"):
    return {"Authorization": f"Bearer {_svc(list(scope), sub)}"}


# ── funciones puras ─────────────────────────────────────────────────────────
def test_hora_de_pared_y_siguiente_vela():
    now = _utc("2026-12-03 15:20")                      # 10:20 en Nueva York (EST)
    assert td.wall_now(NY, now) == _wall("2026-12-03 10:20")
    assert td.wall_now("Europe/Berlin", now) == _wall("2026-12-03 16:20")
    t = _wall("2026-12-03 10:15")
    assert td.tf_next_start(td.TIMEFRAMES["15m"], t) == _wall("2026-12-03 10:30")
    assert td.tf_next_start(td.TIMEFRAMES["4h"], t) == _wall("2026-12-03 14:15")
    assert td.tf_next_start(td.TIMEFRAMES["1D"], _wall("2026-12-03")) == _wall("2026-12-04")
    assert td.tf_next_start(td.TIMEFRAMES["1W"], _wall("2026-11-30")) == _wall("2026-12-07")
    assert td.tf_next_start(td.TIMEFRAMES["1M"], _wall("2026-12-01")) == _wall("2027-01-01")


def test_parse_frames_valida():
    assert td.parse_frames("xauusd:15m, NAS100:1h,XAUUSD:15m") == [("XAUUSD", "15m"), ("NAS100", "1h")]
    assert td.parse_frames("") == []
    for bad in ("XAUUSD:7m", "XAUUSD", "GC=F:1h", "XAU USD:1h"):
        with pytest.raises(ValueError):
            td.parse_frames(bad)
    with pytest.raises(ValueError):
        td.parse_frames(",".join(f"S{i}:1m" for i in range(td.MAX_SNAP_FRAMES + 1)))


# ── instantánea ─────────────────────────────────────────────────────────────
def test_instantanea_precio_recorrido_y_vela_en_curso(fake):
    fake.data[("GC=F", "1m")] = _one_minute()
    fake.data[("GC=F", "15m")] = _quarter()
    now = _utc("2026-12-03 15:20")                      # la vela de 10:15 sigue abierta
    out = td.snapshot(["XAUUSD"], [("XAUUSD", "15m")], now=now)
    assert out["missing"] == [] and len(out["items"]) == 1
    it = out["items"][0]
    assert it["symbol"] == "XAUUSD" and it["requested"] == "XAUUSD" and it["decimals"] == td.CATALOG["XAUUSD"].decimals
    assert it["price"] == pytest.approx(105.9) and it["time"] == _wall("2026-12-03 10:29") and it["step"] == 60
    assert it["now"] == _wall("2026-12-03 10:20")
    assert len(it["path"]) == td.SNAP_PATH_BARS
    t, h, lo = it["path"][-1]
    assert t == it["time"] and h == pytest.approx(106.9) and lo == pytest.approx(104.9)
    fr = it["frames"]["15m"]
    assert fr["bar"] == _wall("2026-12-03 10:15")
    assert fr["closed"]["time"] == _wall("2026-12-03 10:00") and fr["closed"]["close"] == 202.0
    assert fr["closed"]["end"] == _wall("2026-12-03 10:15")


def test_instantanea_vela_cerrada_cuando_el_dato_ya_paso_su_final(fake):
    fake.data[("GC=F", "1m")] = _one_minute()
    fake.data[("GC=F", "15m")] = _quarter()
    it = td.snapshot(["XAUUSD"], [("XAUUSD", "15m")], now=_utc("2026-12-03 15:31"))["items"][0]
    fr = it["frames"]["15m"]
    assert fr["closed"]["time"] == _wall("2026-12-03 10:15") and fr["closed"]["close"] == 203.0
    assert fr["bar"] == _wall("2026-12-03 10:30") and fr["closed"]["end"] == _wall("2026-12-03 10:30")


def test_instantanea_base_alternativa_y_faltantes(fake):
    # Sin velas de 1m: usa la de 5m. Los símbolos sin datos o inexistentes van a
    # `missing`; un error de la fuente (XAUUSD aquí) cuenta como temporal.
    fake.data[("EURUSD=X", "5m")] = _frame(pd.date_range("2026-12-03 09:00", periods=12, freq="5min", tz=NY),
                                           1.08 + np.arange(12) * 0.001, vol=0.0)
    out = td.snapshot(["EURUSD", "XAUUSD", "ZZZZZZZ", "ABCD"], [],
                      now=_utc("2026-12-03 15:00"))
    assert [i["symbol"] for i in out["items"]] == ["EURUSD"]
    assert out["items"][0]["step"] == 300 and out["items"][0]["frames"] == {}
    reasons = {m["symbol"]: m["reason"] for m in out["missing"]}
    assert reasons == {"XAUUSD": "unavailable", "ZZZZZZZ": "unknown", "ABCD": "nodata"}


def test_instantanea_fuente_caida_es_temporal(fake):
    fake.fail = True
    out = td.snapshot(["XAUUSD"], [], now=_utc("2026-12-03 15:00"))
    assert out["items"] == [] and out["missing"] == [{"symbol": "XAUUSD", "reason": "unavailable"}]


def test_temporalidad_sin_datos_no_tumba_el_simbolo(fake):
    fake.data[("GC=F", "1m")] = _one_minute()
    it = td.snapshot(["XAUUSD"], [("XAUUSD", "1h")], now=_utc("2026-12-03 15:20"))["items"][0]
    assert it["price"] == pytest.approx(105.9) and it["frames"] == {}


# ── auth y HTTP ─────────────────────────────────────────────────────────────
def test_scope_de_alertas_aislado(auth_env):  # noqa: F811
    ok = aula.require_alerts_service(authorization=f"Bearer {_svc(['terminal_alerts'], 'svc:alertas')}")
    assert ok == {"id": "svc:alertas", "role": "service"}
    # Un token de usuario del terminal o de Quant no entra en el evaluador.
    for scope in (["terminal"], ["quant"], [], ["noticias"]):
        with pytest.raises(HTTPException) as e:
            aula.require_alerts_service(authorization=f"Bearer {_svc(scope)}")
        assert e.value.status_code == 403
    # Un JWT de sesión (sin typ=svc) tampoco, aunque lleve el scope.
    with pytest.raises(HTTPException) as e:
        aula.require_alerts_service(authorization=f"Bearer {_jwt({'sub': 'u1', 'scope': ['terminal_alerts']})}")
    assert e.value.status_code == 403
    for bad in (None, "Bearer x.y.z", f"Bearer {_jwt({'sub': 's', 'typ': 'svc', 'scope': ['terminal_alerts']}, ttl=-5)}"):
        with pytest.raises(HTTPException) as e:
            aula.require_alerts_service(authorization=bad)
        assert e.value.status_code == 401
    # Y el scope de alertas no abre Quant ni el resto del terminal.
    svc = f"Bearer {_svc(['terminal_alerts'])}"
    for gate in (aula.require_access, aula.require_terminal):
        with pytest.raises(HTTPException) as e:
            gate(authorization=svc)
        assert e.value.status_code == 403


def test_snapshot_http_y_marca_blanca(svc_client, fake):
    fake.data[("GC=F", "1m")] = _one_minute()
    fake.data[("GC=F", "15m")] = _quarter()
    r = svc_client.get("/api/terminal/snapshot?symbols=XAUUSD,ZZZZZZZ&frames=XAUUSD:15m", headers=_svc_h())
    assert r.status_code == 200, r.text
    body = r.json()
    assert [i["symbol"] for i in body["items"]] == ["XAUUSD"] and "15m" in body["items"][0]["frames"]
    assert body["missing"] == [{"symbol": "ZZZZZZZ", "reason": "unknown"}]
    assert not LEAK_RE.search(r.text.replace('"^', ""))
    assert svc_client.get("/api/terminal/snapshot?symbols=XAUUSD&frames=XAUUSD:7m", headers=_svc_h()).status_code == 422
    assert svc_client.get("/api/terminal/snapshot?symbols=XAUUSD").status_code == 401
    # Tokens de usuario: no; y el token de servicio no abre las rutas de usuario.
    for scope in (("terminal",), ("quant",)):
        assert svc_client.get("/api/terminal/snapshot?symbols=XAUUSD",
                              headers=_svc_h(scope, "u1")).status_code == 403
    assert svc_client.get("/api/terminal/catalog", headers=_svc_h()).status_code == 403


def test_snapshot_limite_propio(svc_client, fake, monkeypatch):
    fake.data[("GC=F", "1m")] = _one_minute()
    monkeypatch.setattr(tapi, "_svc_limiter", tapi.hardening.RateLimiter(per_min=60, burst=1))
    a = svc_client.get("/api/terminal/snapshot?symbols=XAUUSD", headers=_svc_h())
    b = svc_client.get("/api/terminal/snapshot?symbols=XAUUSD", headers=_svc_h())
    assert (a.status_code, b.status_code) == (200, 429) and b.headers.get("Retry-After")
