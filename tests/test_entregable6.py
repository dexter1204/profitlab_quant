"""Entregable 6 — Options Analytics.

  · griegas (Δ, Γ, Θ, ν, ρ, Vanna, Charm) contra QuantLib (referencia independiente,
    tests/fixtures/quantlib_greeks.json generado con tests/fixtures/gen_quantlib_greeks.py);
  · exposiciones en USD con unidades y convención de signo coherentes con GEX/DEX;
  · smile OTM, forward por paridad, RR/BF sin extrapolar, IV imputada excluida;
  · estructura temporal (vol forward, arbitraje de calendario) y vencimiento constante;
  · snapshots: guardado, frecuencia y comparación solo con datos guardados.
"""

import json
import os

import numpy as np
import pandas as pd
import pytest

from api import main
from profitlab import exposures, greeks, instruments, options_analytics as oa, snapshots, timeutil

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "quantlib_greeks.json")


def _utc(ny: str) -> pd.Timestamp:
    return pd.Timestamp(ny).tz_localize("America/New_York").tz_convert("UTC").tz_localize(None)


# ── griegas vs QuantLib ──────────────────────────────────────────────────────
TOL = {"price": 5e-4, "delta": 1e-5, "gamma": 1e-6, "vega": 1e-6, "theta": 1e-5,
       "rho": 1e-5, "vanna": 1e-5, "charm": 2e-3}


@pytest.mark.parametrize("case", json.load(open(FIX))["cases"],
                         ids=lambda c: f"{c['kind']}-S{c['S']}-K{c['K']}-T{round(c['T'] * 365)}")
def test_griegas_coinciden_con_quantlib(case):
    S, K, T, r, q, v, kind = (case[k] for k in ("S", "K", "T", "r", "q", "vol", "kind"))
    ours = {
        "price": greeks.price(S, K, T, r, v, q, kind),
        "delta": greeks.delta(S, K, T, r, v, q, kind),
        "gamma": greeks.gamma(S, K, T, r, v, q),
        "vega": greeks.vega(S, K, T, r, v, q),
        "theta": greeks.theta(S, K, T, r, v, q, kind),
        "rho": greeks.rho(S, K, T, r, v, q, kind),
        "vanna": greeks.vanna(S, K, T, r, v, q),
        "charm": greeks.charm(S, K, T, r, v, q, kind),
    }
    for k, val in ours.items():
        if k not in case:
            continue
        ref = case[k]
        assert abs(float(val) - ref) <= TOL[k] * max(abs(ref), 1.0), (k, float(val), ref)


def test_ejemplo_de_hull():
    # Hull, Options Futures & Other Derivatives: S=49, K=50, r=5 %, σ=20 %, T=20 sem.
    T = 0.3846
    assert greeks.delta(49, 50, T, 0.05, 0.2) == pytest.approx(0.522, abs=1e-3)
    assert greeks.gamma(49, 50, T, 0.05, 0.2) == pytest.approx(0.066, abs=1e-3)
    assert greeks.theta(49, 50, T, 0.05, 0.2) == pytest.approx(-4.31, abs=1e-2)
    assert greeks.vega(49, 50, T, 0.05, 0.2) == pytest.approx(12.1, abs=0.05)
    assert greeks.rho(49, 50, T, 0.05, 0.2) == pytest.approx(8.91, abs=0.01)


# ── cadena sintética con un smile conocido ───────────────────────────────────
def _smile_iv(k):                       # IV(k) con skew bajista y curvatura
    return 0.20 - 0.25 * k + 1.5 * k * k


def _chain(spot=600.0, asof=None, n_exp=3, quotes=True, r=0.045):
    asof = asof if asof is not None else _utc("2026-12-02 11:00")
    rows = []
    for e in range(n_exp):
        exp = timeutil.today_ny(asof) + pd.Timedelta(days=7 * (e + 1) * (e + 1))
        t = float(timeutil.year_fraction([exp], asof)[0])
        F = spot * np.exp(r * t)
        for i in range(-30, 31):
            K = round(spot * (1 + i * 0.005), 2)
            iv = float(_smile_iv(np.log(K / F)))
            for typ in ("call", "put"):
                px = float(greeks.price(spot, K, t, r, iv, 0.0, typ))
                row = {"strike": K, "expiry": exp, "type": typ, "oi": 1000.0 + 50 * abs(i),
                       "iv": iv, "iv_source": "vendor", "last": px, "volume": 5.0, "mult": 100.0}
                row.update({"bid": px * 0.999, "ask": px * 1.001} if quotes else {"bid": np.nan, "ask": np.nan})
                rows.append(row)
    return pd.DataFrame(rows), asof


def _ctx(spot, asof, conv="oi_net"):
    return exposures.ChainContext(spot=spot, asof=asof, dex_convention=conv)


# ── exposiciones ─────────────────────────────────────────────────────────────
def test_unidades_de_las_exposiciones():
    ch, asof = _chain()
    ctx = _ctx(600.0, asof)
    ex = oa.contract_exposures(ch, ctx, "oi_net")
    g = oa.contract_greeks(ch, ctx)
    w = ch["oi"].to_numpy() * 100.0
    assert np.allclose(ex["theta"], g["theta"] * w / 365)          # USD/día
    assert np.allclose(ex["vega"], g["vega"] * w / 100)            # USD/punto de vol
    assert np.allclose(ex["rho"], g["rho"] * w / 100)              # USD/pp de tipo
    assert np.allclose(ex["vanna"], g["vanna"] * w * 600 / 100)
    assert np.allclose(ex["charm"], g["charm"] * w * 600 / 365)
    # Posición larga del OI: vega > 0 siempre; theta < 0 en calls sin dividendo
    # (una put muy ITM con r > 0 puede tener theta > 0: es correcto, no un error).
    call = (ch["type"] == "call").to_numpy()
    assert (ex["vega"] > 0).all() and (ex["theta"][call] < 0).all()


def test_gamma_dealer_es_el_gex_y_dealer_invierte_las_puts():
    ch, asof = _chain()
    ctx = _ctx(600.0, asof, "dealer")
    ex = oa.contract_exposures(ch, ctx, "dealer")
    gex = exposures.gex_per_contract(ch, ctx) * ch["oi"].to_numpy()
    assert np.allclose(ex["gamma"], gex)
    raw = oa.contract_exposures(ch, ctx, "oi_net")
    put = (ch["type"] == "put").to_numpy()
    for gk in oa.GREEKS:
        assert np.allclose(ex[gk][put], -raw[gk][put])
        assert np.allclose(ex[gk][~put], raw[gk][~put])


def test_vanna_y_charm_por_strike_siguen_la_convencion_del_gex():
    ch, asof = _chain()
    ctx = _ctx(600.0, asof, "dealer")
    v = exposures.vanna_by_strike(ch, ctx)
    ex = oa.contract_exposures(ch, ctx, "dealer")
    assert v["vanna"].sum() == pytest.approx(ex["vanna"].sum())


def test_rejilla_de_griegas_huecos_y_totales():
    ch, asof = _chain()
    ctx = _ctx(600.0, asof)
    g = oa.greek_grid(ch, ctx, "oi_net", lo=590, hi=610)
    assert all(590 <= k <= 610 for k in g["strikes"])
    assert set(g["greeks"]) == set(oa.GREEKS)
    # Totales = cadena completa (no solo la ventana).
    full = oa.contract_exposures(ch, ctx, "oi_net")
    assert g["totals"]["vega"]["net"] == pytest.approx(full["vega"].sum())
    assert sum(g["totals_by_expiry"]["vega"]) == pytest.approx(full["vega"].sum())


# ── smile / skew ─────────────────────────────────────────────────────────────
def test_forward_por_paridad():
    ch, asof = _chain()
    exp = sorted(ch["expiry"].unique())[1]
    t = float(timeutil.year_fraction([exp], asof)[0])
    F, src = oa.forward(ch[ch["expiry"] == exp], 600.0, t, 0.045, 0.0)
    assert src == "parity"
    assert F == pytest.approx(600 * np.exp(0.045 * t), rel=2e-4)
    F2, src2 = oa.forward(_chain(quotes=False)[0].query("expiry == @exp"), 600.0, t, 0.045, 0.0)
    assert src2 == "carry" and F2 == pytest.approx(600 * np.exp(0.045 * t))


def test_smile_recupera_atm_y_skew():
    ch, asof = _chain()
    sm = oa.smile_by_expiry(ch, _ctx(600.0, asof))
    assert len(sm) == 3
    for s in sm:
        p = s["points"]
        # Solo OTM: puts por debajo del forward, calls por encima.
        for K, side in zip(p["strike"], p["side"]):
            assert (side == "put") == (K < s["forward"])
        assert s["atm_iv"] == pytest.approx(0.20, abs=2e-3)
        assert s["rr25"] < 0                           # puts más caras (skew bajista)
        assert s["bf25"] > 0                           # curvatura positiva
        # RR25 consistente con IV(k) en los strikes de 25Δ.
        assert s["iv_p25"] > s["atm_iv"] > s["iv_c25"] - 0.02


def test_smile_excluye_iv_imputada_y_no_extrapola():
    ch, asof = _chain(n_exp=1)
    ch.loc[ch["strike"] > 615, "iv_source"] = "median"
    sm = oa.smile_by_expiry(ch, _ctx(600.0, asof))[0]
    assert max(sm["points"]["strike"]) <= 615
    # Sin calls con Δ ≤ 0,10 reales no hay 10Δ call → RR10 = None (no se inventa).
    assert sm["iv_c10"] is None and sm["rr10"] is None


def test_estructura_temporal_y_vol_forward():
    sm = [{"expiry": "a", "dte": 7, "t": 7 / 365, "forward": 1, "atm_iv": 0.30},
          {"expiry": "b", "dte": 30, "t": 30 / 365, "forward": 1, "atm_iv": 0.20},
          {"expiry": "c", "dte": 60, "t": 60 / 365, "forward": 1, "atm_iv": 0.21}]
    ts = oa.term_structure(sm)
    # 0,20²·30 < 0,30²·7 ? 1,2 vs 0,63 → varianza forward positiva
    assert ts[1]["fwd_vol"] == pytest.approx(np.sqrt((0.04 * 30 - 0.09 * 7) / 23))
    sm[1]["atm_iv"] = 0.10                                  # 0,01·30 < 0,09·7 → arbitraje
    ts = oa.term_structure(sm)
    assert ts[1]["fwd_vol"] is None and ts[1]["calendar_arb"]


def test_vencimiento_constante_en_varianza_total():
    sm = [{"t": 7 / 365, "atm_iv": 0.30, "rr25": -0.04, "bf25": 0.01},
          {"t": 60 / 365, "atm_iv": 0.20, "rr25": -0.02, "bf25": 0.005}]
    cm = oa.constant_maturity(sm, 30)
    w = np.interp(30, [7, 60], [0.09 * 7, 0.04 * 60])
    assert cm["atm_iv"] == pytest.approx(np.sqrt(w / 30))
    assert cm["rr25"] == pytest.approx(np.interp(30, [7, 60], [-0.04, -0.02]))
    assert oa.constant_maturity(sm, 90) is None               # fuera del rango: sin extrapolar


# ── snapshots ────────────────────────────────────────────────────────────────
@pytest.fixture
def memdb(monkeypatch):
    monkeypatch.setenv("PROFITLAB_SNAPSHOT_DB", "sqlite:///:memory:")
    snapshots._STORE = None
    yield snapshots.store()
    snapshots._STORE = None


def test_snapshot_frecuencia_y_horario(memdb):
    abierto = _utc("2026-12-02 11:00")
    assert snapshots.due("QQQ", abierto)
    assert not snapshots.due("QQQ", _utc("2026-12-05 11:00"))          # sábado
    assert not snapshots.due("QQQ", _utc("2026-12-02 08:00"))          # premercado
    memdb.save("QQQ", "QQQ", abierto.isoformat(), "view", 600.0, {"cm": {}}, {"v": 1, "expiries": []})
    assert not snapshots.due("QQQ", abierto + pd.Timedelta(minutes=10))
    assert snapshots.due("QQQ", abierto + pd.Timedelta(minutes=31))


def _fake_options(chain, spot=600.0):
    def fake(symbol, max_expiries=4, strike_pct=None, monthlies=0, need_vendor_iv=False):
        inst = instruments.resolve(symbol)
        return main.OptCtx(inst, inst.options, chain.copy(), spot, "aggregates", {"ok": True})
    return fake


@pytest.fixture
def fijo(monkeypatch, memdb):
    asof = _utc("2026-12-02 11:00")
    monkeypatch.setattr(timeutil, "now_utc", lambda: asof)
    monkeypatch.setattr(main, "_cfd_safe", lambda inst, und: None)
    main._CACHE.clear()
    yield asof
    main._CACHE.clear()


def test_endpoint_griegas(monkeypatch, fijo):
    ch, _ = _chain(asof=fijo)
    monkeypatch.setattr(main, "_options", _fake_options(ch))
    d = main.options_greeks("QQQ", exp=3, window=10, convention="dealer")
    assert d["convention"] == "dealer" and d["meta"]["dex_convention"] == "dealer"
    assert set(d["greeks"]) == set(oa.GREEKS) and set(d["units"]) == set(oa.GREEKS)
    n_k, n_e = len(d["strikes"]), len(d["expiries"])
    assert len(d["greeks"]["theta"]["call"]) == n_k and len(d["greeks"]["theta"]["call"][0]) == n_e
    assert d["dte"] == [7, 28, 63]
    assert "dealer_sign" in d["meta"]["estimated"]


def test_endpoint_smile_guarda_snapshot_y_compara_solo_con_lo_guardado(monkeypatch, fijo):
    ch, _ = _chain(asof=fijo)
    monkeypatch.setattr(main, "_options", _fake_options(ch))
    d = main.options_smile("QQQ", exp=8, ref="1d")
    assert d["snapshot_saved"] is True
    assert d["reference"]["found"] is False                            # no hay pasado guardado
    assert len(d["history"]) == 1 and d["history"][0]["cm"]["30d"]["atm_iv"] == pytest.approx(0.2, abs=5e-3)
    # Un día después, la referencia de hace 1 día es el snapshot guardado.
    later = fijo + pd.Timedelta(days=1, minutes=5)
    monkeypatch.setattr(timeutil, "now_utc", lambda: later)
    main._CACHE.clear()
    d2 = main.options_smile("QQQ", exp=8, ref="1d")
    ref = d2["reference"]
    assert ref["found"] and ref["taken_at"] == fijo.isoformat()
    assert len(ref["expiries"]) == 3 and len(ref["expiries"][0]["points"]) > 5
    assert len(d2["history"]) == 2


def test_vencimientos_mensuales_tercer_viernes():
    fr = main._third_fridays(pd.Timestamp("2026-12-03"), 3)
    assert [d.strftime("%Y-%m-%d") for d in fr] == ["2026-12-18", "2027-01-15", "2027-02-19"]
    assert all(d.weekday() == 4 for d in fr)


def test_filtro_de_picos_hampel():
    k = np.linspace(-0.1, 0.1, 21)
    iv = _smile_iv(k)
    iv_bad = iv.copy()
    iv_bad[7] += 0.5                                  # precio viejo: IV disparada
    keep = oa.despike(k, iv_bad)
    assert not keep[7] and keep.sum() == 20
    assert oa.despike(k, iv).all()                    # un smile limpio no pierde puntos


def test_smile_descarta_iv_de_ultimo_precio_sin_volumen_y_duplicados():
    ch, asof = _chain(n_exp=1, quotes=False)
    ch["iv_source"] = "quotes"                        # IV calculada desde el último precio
    ch["volume"] = 0.0
    assert oa.smile_by_expiry(ch, _ctx(600.0, asof)) == []      # sin negociación hoy: fuera
    ch["volume"] = 5.0
    dup = pd.concat([ch, ch.assign(iv=ch["iv"] + 0.002)])       # p. ej. NDX y NDXP
    sm = oa.smile_by_expiry(dup, _ctx(600.0, asof))[0]
    assert len(sm["points"]["strike"]) == len(set(sm["points"]["strike"]))
