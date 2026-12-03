"""Entregable 3 — Volume Profile, Volatility Drift y Net Drift.

Datos FIJOS y reproducibles. Cada prueba fija una propiedad de la definición
documentada en METODOLOGIA.md (no solo "que no falle").
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest
from fastapi import HTTPException

from api import main
from profitlab import instruments, premium_drift as pdrift, realized_vol as rvol, volume_profile as vp
from profitlab.data import polygon as poly

NY = "America/New_York"


@pytest.fixture(autouse=True)
def _limpia():
    for c in (main._CACHE, main._BARS_CACHE, main._BARS_GOOD, main._REF_CACHE, main._DRIFT_OBS,
              poly._INTRADAY_OFF_UNTIL):
        c.clear()
    yield
    for c in (main._CACHE, main._BARS_CACHE, main._BARS_GOOD, main._REF_CACHE, main._DRIFT_OBS):
        c.clear()


def _future(days: int) -> pd.Timestamp:
    return pd.Timestamp.now(tz=NY).tz_localize(None).normalize() + pd.Timedelta(days=days)


def _bars(date: str, closes, vols=None, start="09:30", freq="1min", spread=0.05) -> pd.DataFrame:
    ts = pd.date_range(f"{date} {start}", periods=len(closes), freq=freq)
    c = np.asarray(closes, dtype=float)
    v = np.asarray(vols if vols is not None else [1000.0] * len(c), dtype=float)
    return pd.DataFrame({"ts": ts, "open": c, "high": c + spread, "low": c - spread,
                         "close": c, "volume": v})


def _chain(spot=600.0, volume=10.0, with_vwap=False, mult=None) -> pd.DataFrame:
    rows = []
    for e in range(2):
        for k in range(-5, 6):
            for typ in ("call", "put"):
                r = {"strike": spot + 5 * k, "expiry": _future(7 * (e + 1)), "type": typ,
                     "oi": 1000.0, "iv": 0.2, "bid": 1.0, "ask": 1.2, "last": 1.1, "volume": volume}
                if with_vwap:
                    r["vwap"] = 1.5
                if mult is not None:
                    r["mult"] = mult
                rows.append(r)
    return pd.DataFrame(rows)


def _fake_options(spot, chain):
    def fake(symbol, max_expiries=4, strike_pct=None):
        inst = instruments.resolve(symbol)
        return main.OptCtx(inst, inst.options, chain.copy(), spot, "aggregates", {"ok": True})
    return fake


# ══ Volume Profile ═══════════════════════════════════════════════════════════
def test_reparto_proporcional_al_solape():
    # Vela 100.4–101.0 sobre filas de 0.5: solapa 0.1 con [100, 100.5) y 0.5 con [100.5, 101].
    edges = np.array([100.0, 100.5, 101.0])
    m = vp.allocate([101.0], [100.4], [100.8], [600.0], edges, "range")
    assert m[0].tolist() == pytest.approx([100.0, 500.0])        # antes: 300 / 300


def test_metodos_close_y_hlc3_ponen_todo_en_una_fila():
    edges = np.linspace(100, 102, 5)
    c = vp.allocate([102.0], [100.0], [101.9], [10.0], edges, "close")[0]
    t = vp.allocate([102.0], [100.0], [100.3], [10.0], edges, "hlc3")[0]   # (102+100+100.3)/3 = 100.77
    assert c.tolist() == [0, 0, 0, 10.0]
    assert t.tolist() == [0, 10.0, 0, 0]
    with pytest.raises(ValueError):
        vp.allocate([1.0], [1.0], [1.0], [1.0], edges, "magia")


def test_rejilla_por_tamano_de_fila_anclada():
    e = vp.grid([100.3], [101.2], [100.8], row_size=0.5)
    assert e[0] == pytest.approx(100.0) and e[-1] == pytest.approx(101.5)
    assert np.diff(e) == pytest.approx([0.5] * (len(e) - 1))
    with pytest.raises(ValueError):
        vp.grid([1.0], [1000.0], [500.0], row_size=0.01)          # > 400 filas


def test_poc_empatado_elige_el_mas_cercano_al_centro():
    edges = np.arange(0.0, 6.0)                                   # 5 filas, centro 2.5
    assert vp.poc_index([5, 1, 1, 5, 1], edges) == 3              # filas 0 y 3 empatan; 3.5 está más cerca


def test_poc_en_desarrollo_no_mira_al_futuro_y_se_reinicia_por_sesion():
    H = np.array([101, 101, 105, 105, 101.0])
    L = np.array([100, 100, 104, 104, 100.0])
    C = (H + L) / 2
    V = np.array([10, 10, 100, 100, 5.0])
    edges = vp.grid(L, H, C, bins=10)
    dev = vp.developing(H, L, C, V, edges, groups=["a", "a", "a", "a", "b"])
    for i in range(4):                                            # = perfil de las velas 0..i
        ref = vp.compute(H[:i + 1], L[:i + 1], C[:i + 1], V[:i + 1], edges=edges)
        assert dev["poc"][i] == pytest.approx(ref["poc"])
    assert dev["poc"][1] < 102 and dev["poc"][3] > 104            # el POC migra al llegar el volumen
    assert dev["poc"][4] < 102                                    # sesión "b" arranca de cero


def test_perfiles_por_sesion_suman_el_compuesto():
    H = np.array([101, 102, 103, 104.0]); L = H - 1; C = H - 0.5
    V = np.array([10, 20, 30, 40.0])
    edges = vp.grid(L, H, C, bins=12)
    prof = vp.by_group(H, L, C, V, ["d1", "d1", "d2", "d2"], edges)
    comp = vp.compute(H, L, C, V, edges=edges)
    assert [p["key"] for p in prof] == ["d1", "d2"]
    assert sum(p["total_volume"] for p in prof) == pytest.approx(comp["total_volume"])
    assert prof[0]["poc"] < prof[1]["poc"]


def test_api_volume_profile_semana_con_desarrollo_y_perfiles(monkeypatch):
    d1 = _bars("2026-11-23", [100 + 0.01 * i for i in range(78)], freq="5min")
    d2 = _bars("2026-11-24", [101 + 0.01 * i for i in range(78)], freq="5min")
    monkeypatch.setattr(main, "_intraday_bars_fallback", lambda *a, **k: pd.concat([d1, d2], ignore_index=True))
    r = main.volume_profile("QQQ", bins=24, sessions=5, value_area=0.7, method="range", row_size=None)
    assert len(r["profiles"]) == 2 and r["sessions_found"] == 2
    assert len(r["developing"]["poc"]) == len(r["candles"]) == 156
    assert r["developing"]["time"] == [c["time"] for c in r["candles"]]
    assert r["cfd"] is None                                      # QQQ: ya es el instrumento
    assert any("Se pidieron 5 sesiones" in w for w in r["meta"]["warnings"])
    assert r["meta"]["method"] == "volume_profile_ohlcv_v2_range"
    with pytest.raises(HTTPException) as ex:
        main.volume_profile("QQQ", bins=24, sessions=1, value_area=0.7, method="xx", row_size=None)
    assert ex.value.status_code == 422


def test_api_volume_profile_value_area_cuantizado_en_cache(monkeypatch):
    monkeypatch.setattr(main, "_intraday_bars_fallback", lambda *a, **k: _bars("2026-11-24", [100.0 + i * 0.01 for i in range(60)]))
    main.volume_profile("QQQ", bins=24, sessions=1, value_area=0.7012, method="range", row_size=None)
    main.volume_profile("QQQ", bins=24, sessions=1, value_area=0.6991, method="range", row_size=None)
    assert len([k for k in main._CACHE if k.startswith("vp:")]) == 1


def test_equivalente_cfd_por_razon_de_precios(monkeypatch):
    qqq = _bars("2026-11-24", [500.0, 501.0, 502.0])
    ndx = _bars("2026-11-24", [20000.0, 20040.0])                 # solo los dos primeros minutos
    monkeypatch.setattr(main, "_intraday_bars_fallback", lambda *a, **k: qqq)
    monkeypatch.setattr(main, "_ref_bars", lambda sym: ndx if sym == "^NDX" else None)
    r = main.volume_profile("NAS100", bins=24, sessions=1, value_area=0.7, method="range", row_size=None)
    assert r["cfd"]["ref"] == "^NDX"
    assert r["cfd"]["ratio"] == pytest.approx(20040.0 / 501.0)    # último minuto COMÚN, no el último de QQQ
    assert "cfd_equivalent" in r["meta"]["estimated"]


def test_cache_acotada():
    main._CACHE.clear()
    old_max = main._CACHE_MAX
    try:
        main._CACHE_MAX = 10
        for i in range(25):
            main._cached(f"k{i}", lambda: {"x": 1})
        assert len(main._CACHE) <= 10
        assert "k24" in main._CACHE                               # lo más reciente se conserva
    finally:
        main._CACHE_MAX = old_max


# ══ Volatility Drift ═════════════════════════════════════════════════════════
def test_retornos_intradia_excluyen_el_hueco_nocturno():
    a = _bars("2026-11-23", [100.0, 100.1, 100.2])
    b = _bars("2026-11-24", [110.0, 110.1])                       # +10 % de hueco
    df = pd.concat([a, b], ignore_index=True)
    r = rvol.intraday_returns(df["ts"], df["close"])
    assert math.isnan(r[0]) and math.isnan(r[3])
    assert np.nanmax(np.abs(r)) < 0.002


def test_api_vol_drift_hay_lectura_desde_la_primera_vela(monkeypatch):
    rng = np.random.default_rng(1)
    prev = 100 * np.exp(np.cumsum(rng.normal(0, 0.001, 120)))
    today = prev[-1] * 1.03 * np.exp(np.cumsum(rng.normal(0, 0.001, 3)))   # solo 3 velas hoy
    df = pd.concat([_bars("2026-11-23", prev), _bars("2026-11-24", today)], ignore_index=True)
    monkeypatch.setattr(main, "_intraday_bars_fallback", lambda *a, **k: df)
    monkeypatch.setattr(main, "_options", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("sin cadena")))
    r = main.volatility_drift("QQQ", window=20)
    assert len(r["t"]) == 3 and r["arv"][0] is not None          # antes: error con < 22 velas
    assert r["warmup_points"] == 3
    rets = rvol.intraday_returns(df["ts"], df["close"])
    valid = pd.Series(rets).dropna()
    exp = valid.iloc[-20:].std(ddof=1) * math.sqrt(252 * 390) * 100
    assert r["arv"][-1] == pytest.approx(exp, rel=1e-12)          # sin el retorno del hueco
    assert set(r["rv"]) == {"10", "20", "60"}
    assert r["iv"] is None


def test_z_score_intradia_misma_franja_y_estado():
    days = pd.bdate_range("2026-10-01", periods=12)
    frames, rng = [], np.random.default_rng(7)
    for i, d in enumerate(days):
        sig = 0.004 if i == len(days) - 1 else 0.001              # hoy: 4× la volatilidad habitual
        c = 100 * np.exp(np.cumsum(rng.normal(0, sig, 30)))
        frames.append(_bars(d.strftime("%Y-%m-%d"), c, freq="5min"))
    df = pd.concat(frames, ignore_index=True)
    by = rvol.session_rv_upto(df["ts"], df["close"], 9 * 60 + 30 + 5 * 29, 5.0)
    now_v = by.pop(days[-1].date())[0]
    z = rvol.zscore(now_v, [v for v, _ in by.values()])
    assert z["n"] == 11 and z["value"] > 3
    assert rvol.state_from_z(z["value"]) == "expansion"
    assert rvol.state_from_z(-1.2) == "contraction" and rvol.state_from_z(0.3) == "normal"
    assert rvol.zscore(1.0, [1, 2, 3]) is None                    # muestra < 5: sin z


def test_hv_y_parkinson_reproducen_la_formula():
    c = np.array([100, 101, 99, 102, 103, 101, 104.0])
    exp = np.log(c[1:] / c[:-1])[-5:].std(ddof=1) * math.sqrt(252) * 100
    assert rvol.hv_series(c, 5).iloc[-1] == pytest.approx(exp)
    h, l_ = np.array([101.0, 102, 103]), np.array([99.0, 100, 101])
    pk = math.sqrt(sum(np.log(h / l_) ** 2) / (4 * math.log(2) * 3)) * math.sqrt(252) * 100
    assert rvol.parkinson(h, l_, 3) == pytest.approx(pk)
    assert rvol.state_from_ratio(1.3) == "expansion" and rvol.state_from_ratio(0.7) == "contraction"


def test_vix_usa_su_propio_indice(monkeypatch):
    seen = []

    def bars(sym, **k):
        seen.append(sym)
        return _bars("2026-11-24", [15 + 0.1 * ((-1) ** i) for i in range(40)])
    monkeypatch.setattr(main, "_intraday_bars_fallback", bars)
    monkeypatch.setattr(main, "_options", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    r = main.volatility_drift("VIX", window=10)
    assert seen[0] == "VIX" and r["price_symbol"] == "VIX"        # antes: siempre fallaba
    assert any("propio índice" in w for w in r["meta"]["warnings"])


# ══ Net Drift ════════════════════════════════════════════════════════════════
def test_prima_usa_vwap_y_multiplicador():
    ch = _chain(volume=10.0, with_vwap=True, mult=10.0)
    t = pdrift.premium_totals(ch)
    n_calls = int((ch["type"] == "call").sum())
    assert t["calls"] == pytest.approx(n_calls * 10 * 1.5 * 10)   # vol × VWAP × mult (no mid × 100)
    assert t["price_source_share"]["vwap"] == pytest.approx(1.0)
    sin = pdrift.premium_totals(_chain(volume=10.0))
    assert sin["calls"] == pytest.approx(n_calls * 10 * 1.1 * 100)
    assert sin["price_source_share"]["mid"] == pytest.approx(1.0)


def test_mid_invalido_cae_al_ultimo_precio():
    ch = _chain()
    ch["bid"], ch["ask"] = 2.0, 1.0                               # cotización cruzada: no es un mid
    price, src = pdrift.contract_prices(ch)
    assert (src == "last").all() and (price == 1.1).all()


def test_curva_estimada_propiedades():
    close = np.array([100, 101, 100.5, 102, 101, 103.0])
    vol = np.array([10, 20, 5, 40, 10, 15.0])
    c = pdrift.estimated_curve(close, vol, 1000.0, 400.0)
    assert c["call"][-1] == 1000.0 and c["put"][-1] == -400.0     # termina en los totales reales
    assert np.all(np.diff(c["call"]) >= 0) and np.all(np.diff(c["put"]) <= 0)
    assert c["w_call"].sum() == pytest.approx(1) and c["w_put"].sum() == pytest.approx(1)
    flat = pdrift.estimated_curve(np.full(4, 100.0), np.array([1, 1, 2, 4.0]), 80.0, 80.0)
    assert flat["call"].tolist() == pytest.approx([10, 20, 40, 80])   # precio plano → solo volumen


def test_api_net_drift_sin_volumen_es_200_con_motivo(monkeypatch):
    monkeypatch.setattr(main, "_options", _fake_options(600.0, _chain(volume=0.0)))
    monkeypatch.setattr(main, "_intraday_bars_fallback", lambda *a, **k: _bars("2026-11-24", [600.0] * 30))
    r = main.net_drift("QQQ", exp=2, strike_pct=0.2)
    assert r["state"] == "no_volume" and r["message"]
    assert r["call_drift"] == [] and r["totals"]["gross"] == 0
    assert len(r["price"]) == 30                                  # el precio sí se muestra


def test_motivo_sin_volumen_segun_hora():
    assert "Premercado" in main._no_volume_reason(pd.Timestamp("2026-11-24 08:10"))
    assert "fin de semana" in main._no_volume_reason(pd.Timestamp("2026-11-22 12:00"))
    r = main._no_volume_reason(pd.Timestamp("2026-11-24 09:40"))
    assert "Primeros minutos" in r and "retraso" not in r   # marca blanca: sin el retraso del plan


def test_api_net_drift_ok_y_ambito_declarado(monkeypatch):
    ch = _chain(volume=10.0)
    monkeypatch.setattr(main, "_options", _fake_options(600.0, ch))
    monkeypatch.setattr(main, "_intraday_bars_fallback",
                        lambda *a, **k: _bars("2026-11-24", [600 + 0.1 * i for i in range(60)]))
    r = main.net_drift("QQQ", exp=2, strike_pct=0.2)
    assert r["state"] == "ok"
    assert r["scope"] == {"expiries": 2, "strike_pct": 0.2, "contracts": len(ch), "underlying": "QQQ"}
    assert r["call_drift"][-1] == pytest.approx(r["totals"]["call_drift"])
    assert len(r["ts"]) == len(r["call_drift"]) == 60
    assert "curve" in r["meta"]["estimated"] and "premium_price" in r["meta"]["estimated"]


def test_api_net_drift_sin_velas_devuelve_totales(monkeypatch):
    monkeypatch.setattr(main, "_options", _fake_options(600.0, _chain(volume=10.0)))
    monkeypatch.setattr(main, "_intraday_bars_fallback", lambda *a, **k: None)
    r = main.net_drift("QQQ", exp=2, strike_pct=0.2)
    assert r["state"] == "no_bars" and r["totals"]["call_drift"] > 0


def test_muestras_observadas_solo_en_sesion_y_con_cambio():
    tot = {"calls": 100.0, "puts": 50.0, "gross": 150.0}
    t0 = pd.Timestamp("2026-11-24 10:00")                         # dato de las 09:45 (15 min de retraso)
    assert main._drift_observe("k", tot, t0) is None              # 1 punto: aún no es curva
    assert main._drift_observe("k", tot, t0 + pd.Timedelta(seconds=30)) is None   # sin cambio: no duplica
    rec = main._drift_observe("k", {**tot, "calls": 120.0}, t0 + pd.Timedelta(minutes=1))
    assert rec["t"] == ["2026-11-24T09:45:00", "2026-11-24T09:46:00"] and rec["calls"] == [100.0, 120.0]
    main._DRIFT_OBS.clear()
    assert main._drift_observe("k", tot, pd.Timestamp("2026-11-24 09:00")) is None   # premercado
    assert main._DRIFT_OBS["k"]["t"] == []
