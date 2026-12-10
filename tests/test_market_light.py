"""Market Data Light — Tesoro (parser con CSV OFICIAL real), analítica
(diferenciales, volatilidad, correlación, alineación) y endpoints (auth, caché,
gzip, marca blanca). Sin red: el Tesoro se sirve desde tests/fixtures y el
mercado con el proveedor FALSO del terminal."""

import gzip
import json
import math
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from api import aula, main
from api import market_light as mlapi
from profitlab import market_light as ml
from profitlab import terminal_data as td
from profitlab import treasury as tsy
from tests.test_terminal_data import LEAK_RE, SECRET, _jwt, _svc, auth_env, fake  # noqa: F401

FIX = Path(__file__).parent / "fixtures"


def _csv(year: int) -> str:
    return (FIX / f"treasury_par_yield_{year}.csv").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def curve():
    return tsy.merge_years([tsy.parse_csv(_csv(y)) for y in (2025, 2026)])


# ════════════════════════════════════════════════════════════════════════════
# Tesoro: parser con el CSV oficial descargado (2026-12-09)
# ════════════════════════════════════════════════════════════════════════════
def test_cabeceras_del_tesoro_a_plazos():
    assert tsy.tenor_key("10 Yr") == "10Y" and tsy.tenor_key('"2 Yr"') == "2Y"
    assert tsy.tenor_key("1 Mo") == "1M" and tsy.tenor_key("1.5 Month") == "1.5M"
    assert tsy.tenor_key("4 Mo") == "4M" and tsy.tenor_key("30 Yr") == "30Y"
    assert tsy.tenor_key("Date") is None and tsy.tenor_key("52 Wk") is None and tsy.tenor_key("") is None


def test_parser_csv_oficial_2026():
    df = tsy.parse_csv(_csv(2026))
    assert list(df.columns) == ["1M", "1.5M", "2M", "3M", "4M", "6M", "1Y", "2Y", "3Y", "5Y", "7Y", "10Y", "20Y", "30Y"]
    assert df.index.is_monotonic_increasing and df.index.is_unique
    assert len(df) == 235                                   # un día hábil por fila, hasta el 9 de diciembre
    last = df.iloc[-1]
    assert df.index[-1] == pd.Timestamp("2026-12-09")
    assert (last["2Y"], last["10Y"], last["30Y"]) == (4.78, 4.92, 5.31)
    assert df.index[0] == pd.Timestamp("2026-01-02") and df.loc["2026-01-02", "10Y"] == 4.19


def test_parser_huecos_y_columnas_de_otros_anios():
    d25 = tsy.parse_csv(_csv(2025))
    # El 1,5 meses aún no se publicaba en febrero de 2025: NaN, sin rellenar.
    assert math.isnan(d25.loc["2025-02-14", "1.5M"]) and d25.loc["2025-02-14", "2M"] == 4.38
    d21 = tsy.parse_csv(_csv(2021))
    assert "4M" not in d21.columns and "1.5M" not in d21.columns
    assert d21.loc["2021-12-31", "10Y"] == 1.52
    both = tsy.merge_years([d21, d25])
    assert list(both.columns)[:3] == ["1M", "1.5M", "2M"]   # unión en orden de la curva
    assert math.isnan(both.loc["2021-12-31", "4M"])


def test_parser_rechaza_formatos_ajenos():
    with pytest.raises(tsy.TreasuryFormatError):
        tsy.parse_csv("Fecha,Valor\n01/01/2026,1\n")
    with pytest.raises(tsy.TreasuryFormatError):
        tsy.parse_csv("Date,Foo\n01/01/2026,1\n")
    # Celdas N/A → NaN; fechas ilegibles → fuera.
    df = tsy.parse_csv('Date,"2 Yr","10 Yr"\n01/05/2026,N/A,4.1\nxx,1,2\n01/02/2026,3.5,4.0\n')
    assert list(df.index) == [pd.Timestamp("2026-01-02"), pd.Timestamp("2026-01-05")]
    assert math.isnan(df.loc["2026-01-05", "2Y"])


def test_curvas_comparadas_usan_el_dia_habil_real(curve):
    cs = {c["key"]: c for c in tsy.compare_curves(curve)}
    assert cs["today"]["date"] == "2026-12-09"
    assert cs["1W"]["date"] == "2026-12-02"
    assert cs["1M"]["date"] == "2026-11-09"
    assert cs["1Y"]["date"] == "2025-12-09"
    pts = {p["tenor"]: p["yield"] for p in cs["today"]["points"]}
    assert pts["10Y"] == 4.92 and len(pts) == 14
    # Objetivo en fin de semana → el último día hábil anterior (sin interpolar).
    row = tsy.row_on_or_before(curve, pd.Timestamp("2026-12-06"))
    assert row.name == pd.Timestamp("2026-12-04")


def test_diferenciales_y_variaciones_en_pb(curve):
    s = tsy.spread_bp(curve, "10Y", "2Y")
    assert s.iloc[-1] == pytest.approx(14.0)                # 4,92 − 4,78
    assert tsy.spread_bp(curve, "30Y", "10Y").iloc[-1] == pytest.approx(39.0)
    assert s.loc["2026-12-08"] == pytest.approx(18.0)       # 5,01 − 4,83
    assert tsy.change_bp(curve["10Y"], 1) == pytest.approx(-9.0)
    assert tsy.change_bp_since(curve["10Y"], pd.DateOffset(years=1)) == pytest.approx((4.92 - curve.loc["2025-12-09", "10Y"]) * 100)
    assert tsy.change_bp(pd.Series([4.0]), 1) is None


def test_hora_oficial_del_dato():
    # 15:30 ET: invierno UTC−5 → 20:30 UTC; verano UTC−4 → 19:30 UTC.
    assert tsy.date_asof(pd.Timestamp("2026-12-09")) == int(pd.Timestamp("2026-12-09 20:30", tz="UTC").timestamp())
    assert tsy.date_asof(pd.Timestamp("2026-07-01")) == int(pd.Timestamp("2026-07-01 19:30", tz="UTC").timestamp())
    assert tsy.date_wall(pd.Timestamp("2026-12-09")) == int(pd.Timestamp("2026-12-09", tz="UTC").timestamp())


def test_carga_con_cache_y_copia_vieja():
    tsy.clear_cache()
    calls = []

    def fetch(year):
        calls.append(year)
        if year in (2025, 2026):
            return _csv(year), "Wed, 09 Dec 2026 20:53:32 GMT"
        return "", None

    now = pd.Timestamp("2026-12-09 23:00", tz="UTC").timestamp()
    r = tsy.load(years=2, now=now, fetch=fetch)
    assert sorted(calls) == [2025, 2026] and not r["stale"] and r["df"].index[-1] == pd.Timestamp("2026-12-09")
    tsy.load(years=2, now=now + 60, fetch=fetch)
    assert len(calls) == 2                                  # dentro del TTL: sin red

    def broken(year):
        raise ConnectionError("down")

    later = now + tsy._ttl_current() + 5
    r2 = tsy.load(years=2, now=later, fetch=broken)
    assert r2["stale"] and r2["df"].index[-1] == pd.Timestamp("2026-12-09")   # copia anterior
    tsy.clear_cache()
    with pytest.raises(tsy.TreasuryUnavailable):
        tsy.load(years=2, now=now, fetch=broken)
    tsy.clear_cache()


# ════════════════════════════════════════════════════════════════════════════
# Analítica pura
# ════════════════════════════════════════════════════════════════════════════
def test_volatilidad_realizada_definicion():
    rng = np.random.default_rng(7)
    closes = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 300)))
    r = np.diff(np.log(closes))
    exp20 = np.std(r[-20:], ddof=1) * math.sqrt(252) * 100
    assert ml.realized_vol(closes, 20) == pytest.approx(exp20, rel=1e-12)
    assert ml.realized_vol(closes, 60, 365) == pytest.approx(np.std(r[-60:], ddof=1) * math.sqrt(365) * 100, rel=1e-12)
    # Caso conocido: rendimientos ±1 % alternos → std = 1 %·√(n/(n−1)).
    c = [100.0]
    for k in range(21):
        c.append(c[-1] * math.exp(0.01 if k % 2 == 0 else -0.01))
    assert ml.realized_vol(c, 20, 1) == pytest.approx(math.sqrt(20 / 19) * 1.0, rel=1e-9)
    assert ml.realized_vol([1, 2, 3], 20) is None


def test_correlacion_pearson_y_spearman_contra_referencias():
    scipy_stats = pytest.importorskip("scipy.stats")
    rng = np.random.default_rng(3)
    x = rng.normal(size=200)
    y = 0.6 * x + rng.normal(size=200)
    assert ml.correlation(x, y) == pytest.approx(np.corrcoef(x, y)[0, 1], abs=1e-12)
    assert ml.correlation(x, y, "spearman") == pytest.approx(scipy_stats.spearmanr(x, y).statistic, abs=1e-12)
    # Con empates (rangos medios) también coincide.
    xt, yt = np.round(x, 0), np.round(y, 0)
    assert ml.correlation(xt, yt, "spearman") == pytest.approx(scipy_stats.spearmanr(xt, yt).statistic, abs=1e-12)
    assert ml.correlation(xt, yt) == pytest.approx(scipy_stats.pearsonr(xt, yt).statistic, abs=1e-12)
    # Casos conocidos.
    assert ml.correlation([1, 2, 3, 4], [2, 4, 6, 8]) == pytest.approx(1.0)
    assert ml.correlation([1, 2, 3, 4], [8, 6, 4, 2]) == pytest.approx(-1.0)
    assert ml.correlation([1, 2, 3, 4], [1, 4, 9, 16], "spearman") == pytest.approx(1.0)   # monótona
    assert ml.correlation([1, 1, 1, 1], [1, 2, 3, 4]) is None                            # constante
    assert ml.correlation([1, 2], [1, 2]) is None


def test_alineacion_por_marca_de_tiempo_sin_rellenar():
    a = pd.Series([100.0, 101.0, 102.0, 103.0, 104.0], index=[0, 3600, 7200, 10800, 14400])
    b = pd.Series([4.00, 4.02, 4.05, 4.01], index=[0, 3600, 10800, 14400])    # falta 7200
    pr = ml.pair_returns(a, b, "log", "bp", max_gap=3600)
    # Comunes: 0, 3600, 10800, 14400 → saltos 3600, 7200 (descartado), 3600.
    assert list(pr.index) == [3600, 14400]
    assert pr.loc[3600, "a"] == pytest.approx(math.log(101 / 100))
    assert pr.loc[3600, "b"] == pytest.approx(2.0)                          # +2 pb
    assert pr.loc[14400, "b"] == pytest.approx(-4.0)
    assert pr.loc[14400, "a"] == pytest.approx(math.log(104 / 103))
    # Con salto máximo diario, el hueco se acepta pero NUNCA se rellena 7200.
    pr2 = ml.pair_returns(a, b, "log", "bp", max_gap=6 * 86400)
    assert list(pr2.index) == [3600, 10800, 14400]
    assert pr2.loc[10800, "a"] == pytest.approx(math.log(103 / 101))


def test_rendimientos_de_bonos_en_pb_no_log():
    y = pd.Series([4.00, 4.10, 3.95])
    assert list(ml.transform(y, "bp").dropna().round(8)) == [10.0, -15.0]
    assert ml.transform(y, "log").dropna().iloc[0] == pytest.approx(math.log(4.10 / 4.00))


def test_observaciones_horarias_desde_velas_de_30m():
    t0 = int(pd.Timestamp("2026-12-08 09:30").timestamp())
    idx = pd.DataFrame({"time": [t0 + k * 1800 for k in range(5)], "close": [1, 2, 3, 4, 5.0]})   # 09:30 … 11:30
    s = ml.hourly_levels(idx)
    # Velas que terminan en hora en punto: 09:30→10:00 (1), 10:30→11:00 (3), 11:30→12:00 (5).
    hrs = [pd.Timestamp(t, unit="s").strftime("%H:%M") for t in s.index]
    assert hrs == ["10:00", "11:00", "12:00"] and list(s) == [1, 3, 5]
    # La vela en curso (termina después de ahora) no cuenta.
    assert list(ml.hourly_levels(idx, now_wall=t0 + 2 * 3600 - 1)) == [1, 3]


def test_matriz_por_pares_con_n_y_simetria():
    n = 80
    idx = np.arange(n) * 86400
    rng = np.random.default_rng(1)
    pa = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    pb = 50 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    yld = 4 + np.cumsum(rng.normal(0, 0.03, n))
    legs = {"A": ml.Leg(pd.Series(pa, index=idx), "log", "daily"),
            "B": ml.Leg(pd.Series(pb, index=idx).iloc[::2], "log", "daily"),     # la mitad de días
            "Y": ml.Leg(pd.Series(yld, index=idx), "bp", "official_daily")}
    m = ml.corr_matrix(legs, window=60, method="pearson", max_gap=6 * 86400)
    M, N = m["matrix"], m["n"]
    assert m["symbols"] == ["A", "B", "Y"]
    assert M[0][0] == 1.0 and M[0][1] == M[1][0] and M[0][2] == M[2][0]
    assert N[0][2] == 60 and N[0][1] == 39                                    # 40 comunes → 39 rendimientos
    ra = np.diff(np.log(pa))[-60:]
    ry = np.diff(yld)[-60:] * 100
    assert M[0][2] == pytest.approx(np.corrcoef(ra, ry)[0, 1], abs=1e-12)
    # Con muy pocas observaciones no se publica.
    short = {"A": legs["A"], "C": ml.Leg(pd.Series(pa[:8], index=idx[:8]), "log", "daily")}
    assert ml.corr_matrix(short, 60, "pearson", 6 * 86400)["matrix"][0][1] is None


def test_correlacion_movil_coincide_con_pandas():
    n = 120
    idx = np.arange(n) * 86400
    rng = np.random.default_rng(5)
    a = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, 0.01, n))), index=idx)
    b = pd.Series(4 + np.cumsum(rng.normal(0, 0.02, n)), index=idx)
    pts = ml.rolling_corr(ml.Leg(a, "log", "daily"), ml.Leg(b, "bp", "daily"), 30, 6 * 86400)
    ra, rb = np.log(a).diff().dropna(), (b.diff() * 100).dropna()
    assert len(pts) == len(ra) - 29
    assert pts[-1]["value"] == pytest.approx(np.corrcoef(ra.iloc[-30:], rb.iloc[-30:])[0, 1], abs=1e-4)


def _daily_frame(start: str, closes) -> pd.DataFrame:
    t = [int(d.timestamp()) for d in pd.bdate_range(start, periods=len(closes))]
    c = np.asarray(closes, dtype=float)
    return pd.DataFrame({"time": t, "open": c, "high": c + 1, "low": c - 1, "close": c, "volume": 0.0})


def test_rendimientos_por_periodo_y_52_semanas():
    df = _daily_frame("2025-06-02", np.linspace(100, 200, 400))
    last_t = pd.Timestamp(int(df["time"].iloc[-1]), unit="s")
    pr = ml.period_returns(df)
    assert pr["1D"] == pytest.approx((df["close"].iloc[-1] / df["close"].iloc[-2] - 1) * 100)
    wk = df[df["time"] <= int((last_t - pd.Timedelta(days=7)).timestamp())]["close"].iloc[-1]
    assert pr["1W"] == pytest.approx((df["close"].iloc[-1] / wk - 1) * 100)
    ytd_ref = df[df["time"] < int(pd.Timestamp(year=last_t.year, month=1, day=1).timestamp())]["close"].iloc[-1]
    assert pr["YTD"] == pytest.approx((df["close"].iloc[-1] / ytd_ref - 1) * 100)
    rg = ml.range_52w(df)
    assert rg["high"] == pytest.approx(201.0) and rg["percentile"] == pytest.approx(100.0)
    assert rg["position_pct"] == pytest.approx((200 - rg["low"]) / (201 - rg["low"]) * 100)
    assert ml.percentile_rank([1, 2, 3, 4], 2) == 50.0


def test_hora_de_pared_a_epoch_real():
    t = int(pd.Timestamp("2026-12-09 15:45").timestamp())          # 15:45 Nueva York (invierno)
    assert ml.wall_to_epoch(t, "America/New_York") == int(pd.Timestamp("2026-12-09 20:45", tz="UTC").timestamp())
    t = int(pd.Timestamp("2026-07-09 15:45").timestamp())          # verano
    assert ml.wall_to_epoch(t, "America/New_York") == int(pd.Timestamp("2026-07-09 19:45", tz="UTC").timestamp())


def test_parametros_de_correlacion():
    assert ml.parse_corr_params("60", "1d", "Pearson", None) == (60, "1D", "pearson", ml.CORR_SYMBOLS)
    assert ml.parse_corr_params(250, "1h", "spearman", "xauusd, dxy")[3] == ("XAUUSD", "DXY")
    for bad in (("30", "1D", "pearson", None), ("60", "4h", "pearson", None),
                ("60", "1D", "kendall", None), ("60", "1D", "pearson", "XAUUSD"),
                ("60", "1D", "pearson", "XAUUSD,AAPL"), ("x", "1D", "pearson", None)):
        with pytest.raises(ValueError):
            ml.parse_corr_params(*bad)


# ════════════════════════════════════════════════════════════════════════════
# Integración con el proveedor FALSO del terminal + Tesoro desde el fixture
# ════════════════════════════════════════════════════════════════════════════
def _intraday(step_min: int, days: int, base: float, tz="America/New_York", end="2026-12-09 15:45"):
    stamps = pd.date_range(end=pd.Timestamp(end), periods=days * 24 * 60 // step_min, freq=f"{step_min}min").tz_localize(tz)
    rng = np.random.default_rng(int(base) % 1000)
    c = base * np.exp(np.cumsum(rng.normal(0, 0.001, len(stamps))))
    return pd.DataFrame({"ts": stamps, "open": c, "high": c * 1.001, "low": c * 0.999, "close": c, "volume": 10.0})


def _daily_raw(base: float, n=400, tz="America/New_York"):
    stamps = pd.bdate_range(end="2026-12-09", periods=n).tz_localize(tz)
    rng = np.random.default_rng(int(base * 7) % 1000)
    c = base * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    return pd.DataFrame({"ts": stamps, "open": c, "high": c * 1.01, "low": c * 0.99, "close": c, "volume": 0.0})


@pytest.fixture
def market(fake, monkeypatch):  # noqa: F811
    for psym, base in (("GC=F", 3800), ("CL=F", 80), ("BZ=F", 86), ("^NDX", 26000), ("^DJI", 50000),
                       ("^GSPC", 7200), ("BTC-USD", 49000), ("DX-Y.NYB", 104), ("^TNX", 4.9), ("^TYX", 5.3)):
        fake.data[(psym, "15m")] = _intraday(15, 6, base)
        fake.data[(psym, "30m")] = _intraday(30, 20, base, end="2026-12-09 15:30")
        fake.data[(psym, "1d")] = _daily_raw(base)
    tsy.clear_cache()
    monkeypatch.setattr(tsy, "_download", lambda y: (_csv(y), None) if y in (2025, 2026) else ("", None))
    monkeypatch.setattr(tsy, "load", lambda years=3, now=None, fetch=None:
                        {"df": tsy.merge_years([tsy.parse_csv(_csv(y)) for y in (2025, 2026)]),
                         "fetched_at": time.time(), "last_modified": None, "stale": False})
    mlapi.clear_cache()
    yield fake
    mlapi.clear_cache()
    tsy.clear_cache()


def test_paneles_con_datos_del_terminal(market):
    ov = ml.overview()
    tiles = {t["symbol"]: t for t in ov["tiles"]}
    assert all(t["available"] for t in tiles.values()), [t for t in tiles.values() if not t["available"]]
    assert tiles["XAUUSD"]["asof"] == int(pd.Timestamp("2026-12-09 20:45", tz="UTC").timestamp())
    ys = {y["symbol"]: y for y in ov["yields"]}
    assert ys["US10Y"]["last"] == 4.92 and ys["10Y-2Y"]["last"] == pytest.approx(14.0)
    assert ys["US10Y"]["nature"] == "official_daily" and ys["US10Y"]["date"] == "2026-12-09"

    b = ml.bonds()
    assert b["intraday"]["US02Y"]["available"] is False                    # no está en el catálogo
    assert b["intraday"]["US10Y"]["nature"] == "intraday"
    assert {s["key"]: s["value_bp"] for s in b["spreads"]} == {"10Y-2Y": 14.0, "30Y-10Y": 39.0}

    c1d = ml.correlations(60, "1D", "pearson")
    assert c1d["symbols"] == list(ml.CORR_SYMBOLS) and not c1d["excluded"]
    assert c1d["legs"]["US10Y"]["kind"] == "bp" and c1d["legs"]["XAUUSD"]["kind"] == "log"
    c1h = ml.correlations(60, "1h", "spearman")
    assert [e["symbol"] for e in c1h["excluded"]] == ["US02Y"]
    assert all(0 < c1h["n"][i][i] <= 60 for i in range(len(c1h["symbols"])))

    g = ml.gold()
    assert set(g["relations"]["series"]) == {"DXY", "US10Y"} and g["vol"]["20D"] > 0
    o = ml.oil()
    assert o["spread"]["value"] == pytest.approx(o["BRENT"]["quote"]["last"] - o["WTI"]["quote"]["last"])
    assert ml.crypto()["BTCUSD"]["vol_def"]["periods_per_year"] == 365


# ════════════════════════════════════════════════════════════════════════════
# Endpoints
# ════════════════════════════════════════════════════════════════════════════
@pytest.fixture
def client(market, auth_env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mlapi, "_limiter", mlapi.hardening.RateLimiter(per_min=6000, burst=1000))
    return TestClient(main.app)


def _h(scope=("terminal",), sub="u1"):
    return {"Authorization": f"Bearer {_svc(list(scope), sub)}"}


ROUTES = ("/overview", "/bonds", "/gold", "/oil", "/indices", "/crypto", "/correlations?window=20&tf=1D&method=pearson")


def test_auth_requerida(client):
    for r in ROUTES:
        assert client.get(mlapi.PREFIX + r).status_code == 401
        assert client.get(mlapi.PREFIX + r, headers={"Authorization": "Bearer x.y.z"}).status_code == 401
        assert client.get(mlapi.PREFIX + r, headers=_h(("noticias",))).status_code == 403
        assert client.get(mlapi.PREFIX + r, headers=_h(("terminal_alerts",))).status_code == 403
    caducado = _jwt({"sub": "u1", "typ": "svc", "scope": ["terminal"]}, ttl=-5)
    assert client.get(mlapi.PREFIX + "/overview", headers={"Authorization": f"Bearer {caducado}"}).status_code == 401


def test_endpoints_marca_blanca_gzip_y_etag(client):
    for r in ROUTES:
        res = client.get(mlapi.PREFIX + r, headers=_h())
        assert res.status_code == 200, (r, res.text[:200])
        body = res.json()
        assert "generated_at" in body
        assert not LEAK_RE.search(res.text), (r, LEAK_RE.search(res.text))
        assert "NaN" not in res.text and "Infinity" not in res.text
    res = client.get(mlapi.PREFIX + "/bonds", headers={**_h(), "Accept-Encoding": "gzip"})
    assert res.headers.get("content-encoding") == "gzip" and res.json()["source"]["url"].startswith("https://home.treasury.gov/")
    raw = mlapi._CACHE["bonds"]
    assert json.loads(gzip.decompress(raw.gz)) == json.loads(raw.body)
    etag = res.headers["etag"]
    assert client.get(mlapi.PREFIX + "/bonds", headers={**_h(), "If-None-Match": etag}).status_code == 304
    assert client.get(mlapi.PREFIX + "/scope", headers=_h()).status_code == 404


def test_parametros_invalidos_422(client):
    for q in ("window=30", "tf=4h", "method=kendall", "symbols=XAUUSD", "symbols=XAUUSD,AAPL"):
        assert client.get(mlapi.PREFIX + "/correlations?" + q, headers=_h()).status_code == 422


def test_limite_por_usuario(client, monkeypatch):
    monkeypatch.setattr(mlapi, "_limiter", mlapi.hardening.RateLimiter(per_min=60, burst=2))
    codes = [client.get(mlapi.PREFIX + "/crypto", headers=_h(sub="u9")).status_code for _ in range(4)]
    assert codes[:2] == [200, 200] and 429 in codes[2:]
    # Otro usuario tiene su propio cupo.
    assert client.get(mlapi.PREFIX + "/crypto", headers=_h(sub="u10")).status_code == 200


def test_cache_stale_while_revalidate(monkeypatch):
    mlapi.clear_cache()
    n = {"v": 0}

    def builder():
        n["v"] += 1
        return {"v": n["v"]}

    e1 = mlapi.cached("k", 10, builder, now=time.time())
    assert json.loads(e1.body)["v"] == 1
    e2 = mlapi.cached("k", 10, builder, now=time.time() + 1)
    assert e2 is e1 and n["v"] == 1                                  # fresco: sin recalcular
    started = []
    monkeypatch.setattr(mlapi, "_refresh_bg", lambda key, b: started.append(key))
    e3 = mlapi.cached("k", 10, builder, now=time.time() + 20)       # viejo: se sirve y se refresca aparte
    assert e3 is e1 and started == ["k"]
    e4 = mlapi.cached("k", 10, builder, now=time.time() + 10 * 11)  # demasiado viejo: se recalcula ya
    assert json.loads(e4.body)["v"] == 2

    def boom():
        raise RuntimeError("fuente caída")

    mlapi._CACHE["k"].at = 0                                         # vencido del todo
    assert mlapi.cached("k", 10, boom) is mlapi._CACHE["k"]          # se sirve la última buena
    with pytest.raises(mlapi.HTTPException):
        mlapi.cached("otra", 10, boom)
    mlapi.clear_cache()
