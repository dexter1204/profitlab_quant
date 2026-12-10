"""Trading Terminal — capa de datos (profitlab/terminal_data.py) y endpoints
(api/terminal.py). Sin red: un proveedor FALSO sirve velas fijas."""

import base64
import hashlib
import hmac
import json
import re
import threading
import time

import numpy as np
import pandas as pd
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from api import aula, main
from api import terminal as tapi
from profitlab import terminal_data as td

SECRET = "test-secret-terminal-0123456789"


# ── utilidades ──────────────────────────────────────────────────────────────
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _jwt(payload: dict, ttl: int = 600) -> str:
    now = int(time.time())
    payload = {**payload, "iat": now, "exp": now + ttl}
    h = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    p = _b64(json.dumps(payload).encode())
    s = _b64(hmac.new(SECRET.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest())
    return f"{h}.{p}.{s}"


def _svc(scope, sub="u1"):
    return _jwt({"sub": sub, "typ": "svc", "scope": scope, "role": "student"})


def _frame(stamps, closes, vol=100.0):
    closes = np.asarray(closes, dtype=float)
    return pd.DataFrame({"ts": stamps, "open": closes - 0.5, "high": closes + 1.0,
                         "low": closes - 1.0, "close": closes, "volume": vol})


def _rth_hourly(days=("2026-12-01", "2026-12-02", "2026-12-03"), tz="America/New_York"):
    stamps, closes = [], []
    for d in days:
        for k in range(7):                       # 09:30 … 15:30
            stamps.append(pd.Timestamp(f"{d} 09:30", tz=tz) + pd.Timedelta(hours=k))
            closes.append(100.0 + len(closes))
    return _frame(pd.DatetimeIndex(stamps), closes)


def _fx_hourly(start="2026-12-01 00:00", n=72):
    stamps = pd.date_range(start, periods=n, freq="h", tz="Europe/London")
    return _frame(stamps, 1.08 + np.arange(n) * 0.0001, vol=0.0)


def _daily(start="2026-01-01", n=120, tz="America/New_York"):
    stamps = pd.date_range(start, periods=n, freq="D", tz=tz)
    return _frame(stamps, 50.0 + np.arange(n))


class FakeProvider:
    name = "fake"

    def __init__(self):
        self.calls = []
        self.data = {}
        self.fail = False
        self.delay = 0.0
        self.lock = threading.Lock()

    def symbol_for(self, inst):
        return inst.provider_symbol

    def get_bars(self, symbol, interval, period):
        with self.lock:
            self.calls.append((symbol, interval, period))
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("Yahoo HTTP 429 for 'GC=F' https://query1.finance.yahoo.com/v8 (15 min de retraso)")
        df = self.data.get((symbol, interval))
        if df is None:
            raise RuntimeError("sin datos")
        return df.copy()

    def get_quote(self, symbols):
        return {s: self.data[(s, "15m")].copy() for s in symbols if (s, "15m") in self.data}


@pytest.fixture
def fake(monkeypatch):
    fp = FakeProvider()
    td.register_provider("fake", lambda: fp)
    monkeypatch.setenv("TERMINAL_PROVIDER", "fake")
    td._provider_inst.pop("fake", None)
    td.clear_cache()
    yield fp
    td._provider_inst.pop("fake", None)
    td.clear_cache()


@pytest.fixture
def auth_env(monkeypatch):
    monkeypatch.setattr(aula, "JWT_SECRET", SECRET)
    monkeypatch.delenv("PROFITLAB_DEMO", raising=False)
    monkeypatch.delenv("AULA_ALLOW_SESSION_TOKENS", raising=False)
    monkeypatch.setattr(aula, "resolve_access",
                        lambda tok: {"authenticated": False, "has_access": False,
                                     "user": None, "error": "aula_unreachable"})
    monkeypatch.setattr(tapi, "_limiter", tapi.hardening.RateLimiter(per_min=6000, burst=1000))


@pytest.fixture
def client(fake, auth_env):
    return TestClient(main.app)


def _h(scope=("terminal",), sub="u1"):
    return {"Authorization": f"Bearer {_svc(list(scope), sub)}"}


# ── catálogo ────────────────────────────────────────────────────────────────
REQUIRED = {
    "forex": "EURUSD GBPUSD USDJPY USDCHF AUDUSD NZDUSD USDCAD EURGBP EURJPY GBPJPY USDMXN",
    "metales": "XAUUSD XAGUSD XPTUSD COPPER",
    "indices": "NAS100 US30 SPX500 US2000 GER40 UK100 JP225 FRA40 EU50 HK50 VIX",
    "commodities": "WTI BRENT NATGAS CORN WHEAT COFFEE",
    "cripto": "BTCUSD ETHUSD SOLUSD XRPUSD",
    "acciones": "AAPL MSFT NVDA AMZN META GOOGL TSLA AMD NFLX JPM",
    "etf": "SPY QQQ IWM DIA GLD SLV USO TLT",
    "futuros": "ES NQ YM RTY GC CL",
    "bonos": "US10Y US30Y US5Y US13W",
}
CLASSES = {"forex", "metales", "indices", "acciones", "etf", "futuros", "commodities", "cripto", "bonos"}
VENDOR_RE = re.compile(r"(?i)yahoo|yfinance|polygon|massive|gexbot|retraso|delay")


def test_catalogo_completo_y_coherente():
    for cls, syms in REQUIRED.items():
        for s in syms.split():
            assert s in td.CATALOG, s
            assert td.CATALOG[s].cls == cls, s
    assert sum(1 for i in td.CATALOG.values() if i.cls == "acciones") >= 30
    for i in td.CATALOG.values():
        assert i.cls in CLASSES and i.session in ("24x5", "24x7", "rth")
        assert isinstance(i.decimals, int) and 0 <= i.decimals <= 6
        assert i.name and not VENDOR_RE.search(i.name)
        pub = i.public()
        assert set(pub) == {"symbol", "name", "cls", "decimals", "hasVolume", "session", "tz"}
        assert pub["tz"] == i.tz
        assert i.provider_symbol not in json.dumps(pub) or i.provider_symbol == i.symbol
    # Escala real (no ETF proxy) para los CFD clásicos.
    assert td.CATALOG["XAUUSD"].provider_symbol == "GC=F"
    assert td.CATALOG["NAS100"].provider_symbol == "^NDX"
    assert td.CATALOG["US30"].provider_symbol == "^DJI"
    assert td.CATALOG["SPX500"].provider_symbol == "^GSPC"
    assert td.CATALOG["EURUSD"].provider_symbol == "EURUSD=X"
    assert td.CATALOG["BTCUSD"].provider_symbol == "BTC-USD"
    assert td.CATALOG["US10Y"].provider_symbol == "^TNX"
    # Volumen: falso en forex, índices y bonos.
    assert not any(i.has_volume for i in td.CATALOG.values() if i.cls in ("forex", "indices", "bonos"))
    # Los alias no pisan símbolos del catálogo.
    assert not set(td.ALIASES) & set(td.CATALOG)


def test_catalogo_agrupado_y_resolucion():
    groups = td.catalog_grouped()
    assert [g["cls"] for g in groups][:3] == ["forex", "metales", "indices"]
    assert sum(len(g["instruments"]) for g in groups) == len(td.CATALOG)
    assert td.resolve("us100").symbol == "NAS100"
    assert td.resolve("oro").symbol == "XAUUSD"
    dyn = td.resolve("ABNB")
    assert dyn.dynamic and dyn.cls == "acciones" and dyn.provider_symbol == "ABNB"
    assert td.resolve("BF.B").provider_symbol == "BF-B"
    for bad in ("^GSPC", "GC=F", "EURUSD=X", "TOOLONGTICKER", ""):
        with pytest.raises(td.UnknownSymbol):
            td.resolve(bad)


# ── temporalidades ──────────────────────────────────────────────────────────
def test_mapa_de_temporalidades():
    assert list(td.TIMEFRAMES) == ["1m", "2m", "3m", "5m", "10m", "15m", "30m", "1h", "2h", "4h", "1D", "1W", "1M"]
    fam = {k: (t.base, t.agg) for k, t in td.TIMEFRAMES.items()}
    assert fam["2m"] == ("1m", 2) and fam["3m"] == ("1m", 3) and fam["10m"] == ("5m", 10)
    assert fam["2h"] == ("60m", 120) and fam["4h"] == ("60m", 240)
    assert fam["1W"] == ("1d", "W") and fam["1M"] == ("1d", "M")
    days = lambda p: 10 ** 6 if p == "max" else int(p[:-1])  # noqa: E731
    for t in td.TIMEFRAMES.values():
        assert t.base in td.BASE_INTERVALS
        lim = {"1m": 7, "5m": 60, "15m": 60, "30m": 60, "60m": 730, "1d": 10 ** 6}[t.base]
        assert days(t.deep) <= lim
    assert td.TIMEFRAMES["1m"].ttl <= 20 and td.TIMEFRAMES["15m"].ttl <= 60 and td.TIMEFRAMES["1D"].ttl >= 300
    with pytest.raises(ValueError):
        td.parse_tf("7m")


# ── normalización ───────────────────────────────────────────────────────────
def test_to_wall_filtra_nulos_ordena_y_deduplica():
    st = pd.DatetimeIndex([pd.Timestamp("2026-12-01 10:00", tz="America/New_York") + pd.Timedelta(minutes=m)
                           for m in (2, 0, 1, 1, 3, 4)])
    df = _frame(st, [102, 100, 101, 111, 103, 104])
    df.loc[4, "close"] = np.nan
    df.loc[5, "high"] = np.inf
    out = td.to_wall(df, "America/New_York", False, True, 60)
    t0 = int((pd.Timestamp("2026-12-01 10:00") - td.EPOCH).total_seconds())
    assert out["time"].tolist() == [t0, t0 + 60, t0 + 120]
    assert out["close"].tolist() == [100, 111, 102]            # el repetido: gana el último
    assert (out["high"] >= out[["open", "close"]].max(axis=1)).all()


def test_to_wall_reloj_ny_para_forex_y_fecha_en_diario():
    st = pd.DatetimeIndex([pd.Timestamp("2026-12-01 14:00", tz="Europe/London")])
    out = td.to_wall(_frame(st, [1.08], vol=500.0), "America/New_York", False, False, 3600)
    assert out["time"].iloc[0] == int((pd.Timestamp("2026-12-01 09:00") - td.EPOCH).total_seconds())
    assert out["volume"].iloc[0] == 0.0                         # forex: sin volumen
    st = pd.DatetimeIndex([pd.Timestamp("2026-12-01 00:00", tz="Europe/London")])
    out = td.to_wall(_frame(st, [1.08]), "America/New_York", True, False)
    assert out["time"].iloc[0] == int((pd.Timestamp("2026-12-01") - td.EPOCH).total_seconds())


def test_velas_anteriores_a_1970_se_descartan():
    st = pd.DatetimeIndex([pd.Timestamp("1969-12-31", tz="UTC"), pd.Timestamp("1970-01-02", tz="UTC")])
    out = td.to_wall(_frame(st, [90, 91]), "UTC", True, False)
    assert out["time"].tolist() == [86400]


def test_punto_en_vivo_se_encaja_en_la_rejilla():
    tz = "America/New_York"
    st = pd.DatetimeIndex([pd.Timestamp("2026-12-01 10:00", tz=tz), pd.Timestamp("2026-12-01 10:05", tz=tz),
                           pd.Timestamp("2026-12-01 10:07:31", tz=tz)])
    out = td.to_wall(_frame(st, [100, 101, 105]), tz, False, True, 300)
    assert len(out) == 2 and out["close"].iloc[-1] == 105 and out["high"].iloc[-1] == 106


# ── agregación ──────────────────────────────────────────────────────────────
def _wall(df, tz="America/New_York", daily=False, vol=True, step=3600):
    return td.to_wall(df, tz, daily, vol, step)


def test_agregacion_4h_rth_anclada_en_la_apertura():
    base = _wall(_rth_hourly())
    assert td.session_anchor(base) == 570
    inst = td.CATALOG["AAPL"]
    out = td.apply_tf(base, td.TIMEFRAMES["4h"], inst)
    day = int((pd.Timestamp("2026-12-01") - td.EPOCH).total_seconds())
    assert out["time"].tolist()[:2] == [day + 570 * 60, day + 810 * 60]   # 09:30 y 13:30
    first = base.iloc[:4]
    r = out.iloc[0]
    assert r.open == first.open.iloc[0] and r.close == first.close.iloc[-1]
    assert r.high == first.high.max() and r.low == first.low.min() and r.volume == first.volume.sum()
    assert len(out) == 6                                       # 2 tramos × 3 días


def test_agregacion_4h_24h_desde_medianoche():
    base = _wall(_fx_hourly(), vol=False)
    out = td.apply_tf(base, td.TIMEFRAMES["4h"], td.CATALOG["EURUSD"])
    mins = ((out["time"] % 86400) // 60).unique().tolist()
    assert set(mins) <= {0, 240, 480, 720, 960, 1200}
    assert out["volume"].eq(0).all()


def test_agregacion_3m_y_2m():
    tz = "America/New_York"
    st = pd.date_range("2026-12-01 09:30", periods=9, freq="min", tz=tz)
    base = _wall(_frame(st, np.arange(9) + 100.0), step=60)
    out = td.apply_tf(base, td.TIMEFRAMES["3m"], td.CATALOG["AAPL"])
    assert len(out) == 3
    assert out["open"].tolist() == [99.5, 102.5, 105.5] and out["close"].tolist() == [102, 105, 108]
    assert (out["time"].diff().dropna() == 180).all()
    assert len(td.apply_tf(base, td.TIMEFRAMES["2m"], td.CATALOG["AAPL"])) == 5


def test_agregacion_semanal_lunes_y_mensual_natural():
    tz = "UTC"
    st = pd.date_range("2026-11-29", periods=10, freq="D", tz=tz)   # domingo 29 → martes 8
    base = _wall(_frame(st, np.arange(10) + 10.0), tz=tz, daily=True, step=86400)
    w = td.aggregate_weekly(base)
    mondays = pd.to_datetime(w["time"], unit="s")
    assert all(d.weekday() == 0 for d in mondays)
    assert mondays.dt.strftime("%Y-%m-%d").tolist() == ["2026-11-23", "2026-11-30", "2026-12-07"]
    assert w["close"].tolist() == [10, 17, 19]
    m = td.aggregate_monthly(base)
    assert pd.to_datetime(m["time"], unit="s").dt.strftime("%Y-%m-%d").tolist() == ["2026-11-01", "2026-12-01"]
    assert m["open"].iloc[0] == 9.5 and m["close"].iloc[0] == 11 and m["close"].iloc[1] == 19
    assert m["volume"].iloc[1] == 800


# ── extremo a extremo con el proveedor falso ────────────────────────────────
def test_get_bars_forma_cache_y_una_sola_descarga(fake):
    fake.data[("AAPL", "60m")] = _rth_hourly()
    fake.delay = 0.05
    res = []
    th = [threading.Thread(target=lambda: res.append(td.get_bars("AAPL", "2h"))) for _ in range(4)]
    [t.start() for t in th]
    [t.join() for t in th]
    assert len(fake.calls) == 1                                  # single-flight
    r = res[0]
    assert set(r) == {"symbol", "tf", "bars", "asof", "partial"}
    assert r["symbol"] == "AAPL" and r["tf"] == "2h" and r["partial"] is True
    assert set(r["bars"][0]) == {"time", "open", "high", "low", "close", "volume"}
    # La familia 60m comparte la serie base: 1h y 4h no descargan otra vez.
    td.get_bars("AAPL", "1h")
    td.get_bars("AAPL", "4h")
    assert len(fake.calls) == 1


def test_refresco_de_cola_y_dato_anterior_si_falla(fake):
    fake.data[("AAPL", "60m")] = _rth_hourly()
    t0 = 1_000_000.0
    r1 = td.get_bars("AAPL", "1h", now=t0)
    bumped = _rth_hourly(days=("2026-12-03", "2026-12-04"))
    bumped.loc[len(bumped) - 1, "close"] = 999.0
    fake.data[("AAPL", "60m")] = bumped
    # Stale-while-revalidate: la petición se sirve al instante desde la caché y
    # el refresco de la cola va en segundo plano.
    stale = td.get_bars("AAPL", "1h", now=t0 + 61)
    assert stale["bars"] == r1["bars"] and stale["asof"] == int(t0)
    assert td.drain(5)
    r2 = td.get_bars("AAPL", "1h", now=t0 + 61)
    assert fake.calls[-1][2] == td.TIMEFRAMES["1h"].tail
    assert r2["bars"][-1]["close"] == 999.0 and len(r2["bars"]) == len(r1["bars"]) + 7
    assert r2["asof"] == int(t0 + 61)
    fake.fail = True
    r3 = td.get_bars("AAPL", "1h", now=t0 + 200)                 # falla la fuente → último dato
    assert td.drain(5)
    r3 = td.get_bars("AAPL", "1h", now=t0 + 200)
    assert r3["bars"] == r2["bars"] and r3["asof"] == int(t0 + 61)


def test_tope_de_velas_y_errores(fake, monkeypatch):
    fake.data[("GC=F", "1d")] = _daily(n=300)
    monkeypatch.setenv("TERMINAL_MAX_BARS", "100")
    r = td.get_bars("XAUUSD", "1D")
    assert len(r["bars"]) == 100 and r["partial"] is True
    assert len(td.get_bars("XAUUSD", "1M")["bars"]) == 10 and td.get_bars("XAUUSD", "1M")["partial"] is False
    with pytest.raises(td.Unavailable):
        td.get_bars("EURUSD", "1h")                              # la fuente no tiene datos
    with pytest.raises(td.UnknownSymbol):
        td.get_bars("GC=F", "1h")
    with pytest.raises(ValueError):
        td.get_bars("XAUUSD", "7m")


def test_ticker_libre_solo_eeuu(fake):
    fake.data[("ABNB", "60m")] = _rth_hourly()
    assert td.get_bars("ABNB", "1h")["symbol"] == "ABNB"
    fake.data[("SAP", "60m")] = _rth_hourly(tz="Europe/Berlin")
    with pytest.raises(td.NoData):
        td.get_bars("SAP", "1h")


# ── búsqueda ────────────────────────────────────────────────────────────────
def test_busqueda_sin_tildes_y_por_clase(fake):
    assert td.search("maíz", validate_plain=False)[0]["symbol"] == "CORN"
    assert td.search("maiz", validate_plain=False)[0]["symbol"] == "CORN"
    assert td.search("oro", validate_plain=False)[0]["symbol"] == "XAUUSD"
    assert td.search("nas", validate_plain=False)[0]["symbol"] == "NAS100"
    assert all(i["cls"] == "metales" for i in td.search("", "metales", validate_plain=False))
    with pytest.raises(ValueError):
        td.search("x", "inventada")


def test_busqueda_sugiere_ticker_libre_validado(fake):
    fake.data[("ABNB", "1d")] = _daily(n=5)
    assert td.search("abnb")[0] == {"symbol": "ABNB", "name": "ABNB", "cls": "acciones",
                                    "decimals": 2, "hasVolume": True, "session": "rth", "tz": "America/New_York"}
    assert all(i["symbol"] != "QQQQ" for i in td.search("qqqq"))   # la fuente no lo tiene


# ── cotizaciones ────────────────────────────────────────────────────────────
def _intraday_two_days(tz="UTC"):
    st = pd.DatetimeIndex([pd.Timestamp(x, tz=tz) for x in
                           ("2026-12-02 22:00", "2026-12-02 23:45", "2026-12-03 00:00", "2026-12-03 12:00")])
    return pd.DataFrame({"ts": st, "open": [99.0, 99.5, 101.0, 103.0], "high": [100.0, 100.5, 106.0, 104.0],
                         "low": [98.0, 99.0, 100.5, 102.0], "close": [99.5, 100.0, 103.0, 105.0],
                         "volume": [5.0, 5.0, 10.0, 20.0]})


def test_cotizacion_desde_intradia():
    raw = _intraday_two_days()
    q = td.quote_from_intraday(td.CATALOG["BTCUSD"], raw, 1234.9)
    assert q == {"symbol": "BTCUSD", "last": 105.0, "change": 5.0, "change_pct": pytest.approx(5.0),
                 "high": 106.0, "low": 100.5, "volume": 30.0, "asof": 1234,
                 # Hora REAL de la vela de `last` (12:00 UTC), no la de la consulta.
                 "bar_time": int(pd.Timestamp("2026-12-03 12:00", tz="UTC").timestamp()), "bar_s": 900}
    # El día es el de la bolsa de la fuente: en Nueva York solo la última vela es del día 3.
    ny = raw.assign(ts=raw["ts"].dt.tz_convert("America/New_York"))
    q_ny = td.quote_from_intraday(td.CATALOG["BTCUSD"], ny, 1.0)
    assert q_ny["change"] == 2.0 and q_ny["high"] == 105.0 and q_ny["volume"] == 20.0
    solo = td.quote_from_intraday(td.CATALOG["BTCUSD"], raw.iloc[2:], 1.0)   # sin día anterior
    assert solo["change"] is None and solo["change_pct"] is None
    assert td.quote_from_intraday(td.CATALOG["EURUSD"], raw, 1.0)["volume"] is None   # forex
    nan = raw.copy()
    nan.loc[3, "close"] = np.nan                                  # vela inválida: se ignora
    assert td.quote_from_intraday(td.CATALOG["BTCUSD"], nan, 1.0)["last"] == 103.0
    nan["close"] = np.nan
    assert td.quote_from_intraday(td.CATALOG["BTCUSD"], nan, 1.0) is None
    assert td.quote_from_intraday(td.CATALOG["BTCUSD"], None, 1.0) is None


def test_quotes_lote_y_cache(fake):
    fake.data[("GC=F", "15m")] = _intraday_two_days("America/New_York")
    rows = td.get_quotes(["XAUUSD", "NOPE1", "EURUSD"], now=100.0)
    assert [r["symbol"] for r in rows] == ["XAUUSD"]             # sin dato → se omite
    assert rows[0]["last"] == 105.0 and rows[0]["change"] == 5.0
    fake.data[("GC=F", "15m")] = _intraday_two_days("America/New_York").assign(close=1.0)
    assert td.get_quotes(["XAUUSD"], now=100.0 + td.QUOTES_TTL - 1)[0]["last"] == 105.0   # caché
    # Vencida: se sirve la última buena y se refresca en segundo plano.
    assert td.get_quotes(["XAUUSD"], now=100.0 + td.QUOTES_TTL + 1)[0]["last"] == 105.0
    assert td.drain(5)
    assert td.get_quotes(["XAUUSD"], now=100.0 + td.QUOTES_TTL + 1)[0]["last"] == 1.0
    with pytest.raises(ValueError):
        td.parse_symbols(",".join(f"S{i}" for i in range(41)))


# ── auth ────────────────────────────────────────────────────────────────────
def test_auth_scopes(auth_env):
    ok = aula.require_terminal(authorization=f"Bearer {_svc(['terminal'])}")
    assert ok["id"] == "u1"
    assert aula.require_terminal(authorization=f"Bearer {_svc(['quant'])}")["id"] == "u1"
    for bad in (["noticias"], ["signals"], []):
        with pytest.raises(HTTPException) as e:
            aula.require_terminal(authorization=f"Bearer {_svc(bad)}")
        assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        aula.require_terminal(authorization=None)
    assert e.value.status_code == 401
    # Un token del terminal NO abre las vistas de pago de Quant.
    with pytest.raises(HTTPException) as e:
        aula.require_access(authorization=f"Bearer {_svc(['terminal'])}")
    assert e.value.status_code == 403


def test_auth_sesion_heredada_igual_que_quant(auth_env, monkeypatch):
    session = f"Bearer {_jwt({'sub': 'u9'})}"
    with pytest.raises(HTTPException) as e:
        aula.require_terminal(authorization=session)
    assert e.value.status_code == 403
    # El antiguo modo transición ya no abre nada (fail closed).
    monkeypatch.setenv("AULA_ALLOW_SESSION_TOKENS", "1")
    with pytest.raises(HTTPException) as e:
        aula.require_terminal(authorization=session)
    assert e.value.status_code == 403
    # Solo pasa si el Aula confirma el acceso (a Quant) por /quant/me.
    monkeypatch.setattr(aula, "resolve_access",
                        lambda tok: {"authenticated": True, "has_access": True,
                                     "user": {"id": "u9"}, "error": None})
    assert aula.require_terminal(authorization=session)["id"] == "u9"


# ── HTTP + marca blanca ─────────────────────────────────────────────────────
LEAK_RE = re.compile(r"(?i)yahoo|yfinance|polygon|massive|gexbot|retraso|delay|=F|=X|\^|-USD|query1")


def test_endpoints_http_y_marca_blanca(client, fake):
    fake.data[("GC=F", "60m")] = _rth_hourly()
    fake.data[("GC=F", "15m")] = _intraday_two_days("America/New_York")
    h = _h()
    r = client.get("/api/terminal/bars/XAUUSD?tf=4h", headers=h)
    assert r.status_code == 200 and r.json()["symbol"] == "XAUUSD" and r.json()["bars"]
    assert client.get("/api/terminal/bars/xauusd?tf=1h", headers=_h(("quant",))).status_code == 200
    c = client.get("/api/terminal/catalog", headers=h)
    assert c.status_code == 200 and "max-age" in c.headers["cache-control"]
    s = client.get("/api/terminal/search?q=oro", headers=h)
    assert s.json()[0]["symbol"] == "XAUUSD"
    q = client.get("/api/terminal/quotes?symbols=XAUUSD,EURUSD", headers=h)
    assert [x["symbol"] for x in q.json()["quotes"]] == ["XAUUSD"]
    fake.fail = True
    errs = [client.get("/api/terminal/bars/EURUSD?tf=1h", headers=h),   # fuente caída
            client.get("/api/terminal/bars/XAUUSD?tf=7m", headers=h),
            client.get("/api/terminal/bars/ZZZZZZZ?tf=1h", headers=h),
            client.get("/api/terminal/bars/GC=F?tf=1h", headers=h)]
    assert [e.status_code for e in errs] == [502, 422, 404, 404]
    for resp in [r, c, s, q, *errs]:
        assert not LEAK_RE.search(resp.text.replace('"^', "")), resp.text[:200]
    assert client.get("/api/terminal/catalog").status_code == 401
    assert client.get("/api/terminal/catalog", headers=_h(("noticias",))).status_code == 403


def test_limite_por_usuario_no_por_token(client, fake, monkeypatch):
    monkeypatch.setattr(tapi, "_limiter", tapi.hardening.RateLimiter(per_min=60, burst=2))
    a = client.get("/api/terminal/catalog", headers=_h(sub="u7"))
    b = client.get("/api/terminal/catalog", headers={"Authorization": f"Bearer {_jwt({'sub': 'u7', 'typ': 'svc', 'scope': ['terminal'], 'n': 2})}"})
    c = client.get("/api/terminal/catalog", headers=_h(sub="u7"))
    assert (a.status_code, b.status_code, c.status_code) == (200, 200, 429)
    assert c.headers.get("Retry-After")
    assert client.get("/api/terminal/catalog", headers=_h(sub="otro")).status_code == 200
