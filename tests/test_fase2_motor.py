"""Fase 2 (auditoría del motor): regresiones de reloj/fecha, retraso declarado,
cadena truncada y estado de los proxies."""

from __future__ import annotations

import numpy as np
import pandas as pd

from profitlab import dataquality, timeutil


def _chain_with_expiry(exp: pd.Timestamp) -> pd.DataFrame:
    rows = []
    for k in np.arange(590, 611, 1.0):
        for typ in ("call", "put"):
            rows.append({"strike": k, "expiry": exp, "type": typ, "oi": 500.0, "iv": 0.2})
    return pd.DataFrame(rows)


def test_vencimiento_de_hoy_no_expira_por_la_noche_en_nueva_york(monkeypatch):
    # 21:00 en Nueva York (EST) = 02:00 UTC del día siguiente. El vencimiento de
    # hoy (NY) sigue siendo de hoy: antes se comparaba con la fecha UTC y la
    # cadena entera se rechazaba como "vieja".
    asof = pd.Timestamp("2026-12-03 02:00")              # naive UTC
    monkeypatch.setattr(timeutil, "now_utc", lambda: asof)
    today_ny = timeutil.today_ny(asof)
    assert today_ny == pd.Timestamp("2026-12-02")
    rep = dataquality.assess_chain(_chain_with_expiry(today_ny), spot=600.0)
    assert not any("expiraron" in i for i in rep["issues"])


def test_vencimiento_de_ayer_si_es_cadena_vieja(monkeypatch):
    asof = pd.Timestamp("2026-12-03 15:00")
    monkeypatch.setattr(timeutil, "now_utc", lambda: asof)
    rep = dataquality.assess_chain(_chain_with_expiry(pd.Timestamp("2026-12-02")), spot=600.0)
    assert any("expiraron" in i for i in rep["issues"])


# ── Cadena cortada por el tope de contratos ─────────────────────────────────
import os
from unittest.mock import patch

from profitlab.data import polygon as poly


def _future(days: int) -> str:
    return (timeutil.today_ny() + pd.Timedelta(days=days)).strftime("%Y-%m-%d")


def _opt(strike, exp, kind):
    return {"details": {"strike_price": strike, "expiration_date": exp, "contract_type": kind},
            "open_interest": 100, "implied_volatility": 0.2, "greeks": {},
            "last_quote": {"bid": 1.0, "ask": 1.1}, "day": {"close": 1.05, "volume": 5}}


def test_tope_de_contratos_descarta_el_vencimiento_a_medias():
    e1, e2 = _future(1), _future(2)
    # 4 contratos completos de e1 y el tope (5) corta e2 tras 1 contrato.
    page = {"results": [_opt(k, e1, t) for k in (99, 100) for t in ("call", "put")]
                        + [_opt(99, e2, "call")],
            "next_url": "http://x/2"}
    with patch.dict(os.environ, {"POLYGON_API_KEY": "k", "POLYGON_MAX_STRIKES": "5"}), \
            patch.object(poly, "_get", lambda path, params=None: page):
        df = poly.option_chain("SPX", max_expiries=4)
    assert sorted(df["expiry"].dt.strftime("%Y-%m-%d").unique()) == [e1]
    assert df.attrs["truncated_dropped"] == e2
    assert df.attrs["truncated_partial"] is False


def test_tope_con_un_solo_vencimiento_se_conserva_marcado():
    e1 = _future(1)
    page = {"results": [_opt(k, e1, t) for k in (98, 99, 100) for t in ("call", "put")],
            "next_url": "http://x/2"}
    with patch.dict(os.environ, {"POLYGON_API_KEY": "k", "POLYGON_MAX_STRIKES": "5"}), \
            patch.object(poly, "_get", lambda path, params=None: page):
        df = poly.option_chain("SPX", max_expiries=4)
    assert df["expiry"].nunique() == 1
    assert df.attrs["truncated_partial"] is True and df.attrs["truncated_dropped"] is None


def test_sin_tope_no_se_marca_nada():
    e1, e2 = _future(1), _future(2)
    page = {"results": [_opt(100, e, t) for e in (e1, e2) for t in ("call", "put")], "next_url": None}
    with patch.dict(os.environ, {"POLYGON_API_KEY": "k"}), \
            patch.object(poly, "_get", lambda path, params=None: page):
        df = poly.option_chain("QQQ", max_expiries=4)
    assert df["expiry"].nunique() == 2
    assert df.attrs["truncated_dropped"] is None and df.attrs["truncated_partial"] is False


# ── Extremo a extremo por main._options ─────────────────────────────────────
from api import main


def _clean_chain(spot: float, attrs: dict | None = None) -> pd.DataFrame:
    rows = []
    for d in (7, 14):
        exp = timeutil.today_ny() + pd.Timedelta(days=d)
        for k in np.arange(spot * 0.95, spot * 1.05, spot * 0.01):
            for typ in ("call", "put"):
                rows.append({"strike": round(k, 2), "expiry": exp, "type": typ, "oi": 800.0, "iv": 0.2,
                             "bid": 1.0, "ask": 1.2, "last": 1.1, "volume": 10.0})
    df = pd.DataFrame(rows)
    df["iv_imputed"] = False
    df.attrs.update(attrs or {})
    return df


def _run_options(monkeypatch, symbol, chain):
    monkeypatch.setattr(main.pdata, "spot_info", lambda und: {"price": 600.0, "source": "aggregates"})
    monkeypatch.setattr(main.pdata, "option_chain", lambda und, **kw: chain.copy())
    token = main._META.set({"warnings": [], "notices": [], "estimated": {}})
    try:
        main._options(symbol, max_expiries=2)
        return dict(main._META.get())
    finally:
        main._META.reset(token)


def test_proxy_limpio_no_degrada_y_la_nota_va_a_notices(monkeypatch):
    meta = _run_options(monkeypatch, "NAS100", _clean_chain(600.0))
    assert meta["warnings"] == []
    assert any("QQQ" in n or "NDX" in n for n in meta["notices"])


def test_aviso_de_cadena_cortada_llega_a_meta(monkeypatch):
    ch = _clean_chain(600.0, {"truncated_dropped": "2027-01-15", "truncated_partial": False})
    meta = _run_options(monkeypatch, "QQQ", ch)
    assert any("2027-01-15" in w and "incompleto" in w for w in meta["warnings"])


# ── Gamma flip declarado como estimación ───────────────────────────────────
from profitlab import metrics


def _gex(strikes, values):
    return pd.DataFrame({"strike": strikes, "gex": values})


def test_gamma_flip_metodo_neto_en_banda():
    v, m = metrics.gamma_flip_with_method(_gex([95, 100, 105], [-5.0, 2.0, 6.0]), spot=100.0)
    assert m == "net_band" and 95 < v < 105
    assert metrics.gamma_flip(_gex([95, 100, 105], [-5.0, 2.0, 6.0]), spot=100.0) == v


def test_gamma_flip_sin_cruce_no_inventa():
    v, m = metrics.gamma_flip_with_method(_gex([95, 100, 105], [1.0, 2.0, 3.0]), spot=100.0)
    assert v is None and m is None


def test_analyze_declara_el_flip_como_estimado(monkeypatch):
    monkeypatch.setattr(main.pdata, "spot_info", lambda und: {"price": 600.0, "source": "aggregates"})
    ch = _clean_chain(600.0)
    # Perfil típico: puts con más OI bajo el spot, calls con más OI encima → hay flip.
    heavy = ((ch["type"] == "put") & (ch["strike"] < 600)) | ((ch["type"] == "call") & (ch["strike"] > 600))
    ch.loc[heavy, "oi"] = 5000.0
    monkeypatch.setattr(main.pdata, "option_chain", lambda und, **kw: ch.copy())
    main._CACHE.clear()
    token = main._META.set({"warnings": [], "notices": [], "estimated": {}})
    try:
        out = main._gamma_payload("QQQ", 24)
        est = dict(main._META.get())["estimated"]
    finally:
        main._META.reset(token)
    assert out["levels"]["gamma_flip"] is not None
    assert "gamma_flip" in est and "estimado" in est["gamma_flip"].lower()


# ── Market Data Light (Fase 3) ──────────────────────────────────────────────
from profitlab import market_light as ml


def test_correlaciones_orden_canonico_y_simbolos_ampliados():
    a = ml.parse_corr_params("60", "1D", "pearson", "btcusd,XAUUSD")
    b = ml.parse_corr_params("60", "1D", "pearson", "XAUUSD,BTCUSD")
    assert a == b and a[3] == ("XAUUSD", "BTCUSD")
    assert ml.parse_corr_params("60", "1D", "pearson", "SPX500,US30Y,BRENT")[3] == ("US30Y", "SPX500", "BRENT")
    import pytest
    with pytest.raises(ValueError):
        ml.parse_corr_params("60", "1D", "pearson", "XAUUSD,FOO")


def test_vela_diaria_de_hoy_se_excluye(monkeypatch):
    now = 1_797_000_000                               # wall-clock en segundos
    monkeypatch.setattr(ml, "wall_now", lambda tz, now_=None: now)
    today = (now // ml.DAY) * ml.DAY
    daily = pd.DataFrame({"time": [today - 2 * ml.DAY, today - ml.DAY, today],
                          "close": [100.0, 101.0, 150.0]})
    out = ml.closed_sessions(daily, "America/New_York")
    assert out["time"].tolist() == [today - 2 * ml.DAY, today - ml.DAY]


def test_activo_declara_el_tipo_de_instrumento():
    assert ml._info("XAUUSD")["instrument_type"] == "futuro_continuo"
    assert "no es el spot" in ml._info("XAUUSD")["instrument_note"]
    assert ml._info("NAS100")["instrument_type"] == "indice_contado"
    assert ml._info("FOO") == {}
