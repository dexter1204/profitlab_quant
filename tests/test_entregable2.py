"""Entregable 2 — Espectro 2D/3D y Delta Surface.

Cubre las causas raíz de la auditoría:
  · tiempo en hora de Nueva York (sin dte duplicado de noche, T intradía real);
  · vencimientos ya expirados excluidos;
  · convención del DEX explícita (delta neta del OI vs. supuesto de dealer);
  · multiplicador por contrato;
  · la superficie cambia con los datos de cada activo (no es un modelo fijo).
"""

import numpy as np
import pandas as pd
import pytest

from api import main
from profitlab import exposures, instruments, timeutil


def _utc(ny: str) -> pd.Timestamp:
    """'2026-12-02 21:00' hora NY → naive UTC (la referencia del motor)."""
    return pd.Timestamp(ny).tz_localize("America/New_York").tz_convert("UTC").tz_localize(None)


# ── tiempo ───────────────────────────────────────────────────────────────────
def test_dte_de_noche_no_duplica_vencimientos():
    # 21:00 NY = 02:00 UTC del día siguiente: antes hoy y mañana salían con dte=0.
    asof = _utc("2026-12-02 21:00")
    assert timeutil.dte(["2026-12-03", "2026-12-04"], asof) == [1, 2]


def test_vencimiento_de_hoy_expira_a_las_16_ny():
    exp = ["2026-12-02"]
    assert not timeutil.is_expired(exp, _utc("2026-12-02 15:59"))[0]
    assert timeutil.is_expired(exp, _utc("2026-12-02 16:00"))[0]


def test_t_intradia_y_minimo_de_una_hora(monkeypatch):
    monkeypatch.delenv("PROFITLAB_MIN_T_HOURS", raising=False)
    t10 = timeutil.year_fraction(["2026-12-02"], _utc("2026-12-02 10:00"))[0]
    assert t10 == pytest.approx(6 / 24 / 365)                  # 6 h hasta el cierre
    t1545 = timeutil.year_fraction(["2026-12-02"], _utc("2026-12-02 15:45"))[0]
    assert t1545 == pytest.approx(1 / 24 / 365)                # suelo de 1 h
    t_week = timeutil.year_fraction(["2026-12-09"], _utc("2026-12-02 16:00"))[0]
    assert t_week == pytest.approx(7 / 365)


# ── cadena sintética determinista ────────────────────────────────────────────
def _chain(spot: float, asof: pd.Timestamp, call_heavy_above: bool = True,
           mult: float | None = None, n_exp: int = 3) -> pd.DataFrame:
    step = round(spot * 0.01, 2)
    rows = []
    for e in range(n_exp):
        exp = timeutil.today_ny(asof) + pd.Timedelta(days=7 * (e + 1))
        for k in range(-10, 11):
            strike = round(spot + k * step, 2)
            for typ in ("call", "put"):
                up = k if call_heavy_above else -k
                oi = max(1000 + 200 * up if typ == "call" else 1000 - 200 * up, 50.0)
                row = {"strike": strike, "expiry": exp, "type": typ, "oi": oi, "iv": 0.2,
                       "bid": 1.0, "ask": 1.2, "last": 1.1, "volume": 10.0}
                if mult is not None:
                    row["mult"] = mult
                rows.append(row)
    return pd.DataFrame(rows)


def _ctx(spot, asof, conv="oi_net"):
    return exposures.ChainContext(spot=spot, asof=asof, dex_convention=conv)


# ── convención del DEX ───────────────────────────────────────────────────────
def test_delta_neta_del_oi_cambia_de_signo_por_strike():
    asof = _utc("2026-12-02 11:00")
    ch = _chain(600.0, asof)
    by_k = exposures.dex_by_strike(ch, _ctx(600.0, asof, "oi_net"))
    assert (by_k["dex"] > 0).any() and (by_k["dex"] < 0).any()


def test_convencion_dealer_es_coherente_con_el_gex():
    # Mismo supuesto que el GEX: dealers largos calls (+Δc) y cortos puts (−Δp).
    asof = _utc("2026-12-02 11:00")
    ch = _chain(600.0, asof)
    is_call = (ch["type"] == "call").to_numpy()
    ctx = _ctx(600.0, asof, "dealer")
    gex = exposures.gex_per_contract(ch, ctx)
    dex = exposures.dex_per_contract(ch, ctx)
    assert (gex[is_call] > 0).all() and (gex[~is_call] < 0).all()
    # Con un signo fijo por tipo, el DEX de dealer es ≥ 0 por construcción
    # (antes era ≤ 0 Y contradecía al GEX).
    assert (dex >= 0).all()
    # oi_net y dealer coinciden en calls y son opuestos en puts.
    raw = exposures.dex_per_contract(ch, _ctx(600.0, asof, "oi_net"))
    assert np.allclose(dex[is_call], raw[is_call])
    assert np.allclose(dex[~is_call], -raw[~is_call])


def test_convencion_desconocida_cae_en_oi_net():
    asof = _utc("2026-12-02 11:00")
    ch = _chain(600.0, asof)
    a = exposures.dex_per_contract(ch, _ctx(600.0, asof, "inventada"))
    b = exposures.dex_per_contract(ch, _ctx(600.0, asof, "oi_net"))
    assert np.allclose(a, b)


def test_multiplicador_por_contrato():
    asof = _utc("2026-12-02 11:00")
    base = _chain(600.0, asof)
    adj = _chain(600.0, asof, mult=10.0)            # contrato ajustado: 10 acciones
    ctx = _ctx(600.0, asof)
    assert exposures.gex_per_contract(adj, ctx) == pytest.approx(exposures.gex_per_contract(base, ctx) / 10)
    assert exposures.dex_per_contract(adj, ctx) == pytest.approx(exposures.dex_per_contract(base, ctx) / 10)


# ── endpoints ────────────────────────────────────────────────────────────────
def _fake_options(spots: dict, chains: dict):
    def fake(symbol, max_expiries=4, strike_pct=None):
        inst = instruments.resolve(symbol)
        und = inst.options
        return main.OptCtx(inst, und, chains[und].copy(), spots[und], "aggregates", {"ok": True})
    return fake


@pytest.fixture
def fijo(monkeypatch):
    asof = _utc("2026-12-02 11:00")
    monkeypatch.setattr(timeutil, "now_utc", lambda: asof)
    main._CACHE.clear()
    yield asof
    main._CACHE.clear()


def test_delta_surface_devuelve_net_call_put_y_declara_la_convencion(monkeypatch, fijo):
    monkeypatch.setattr(main, "_options", _fake_options({"QQQ": 600.0}, {"QQQ": _chain(600.0, fijo)}))
    d = main.delta_surface("QQQ", kind="net", exp=3, window=10, v=2)
    assert d["dex_convention"] == "oi_net" and d["meta"]["dex_convention"] == "oi_net"
    zc, zp, zn = (np.array(d[k], dtype=float) for k in ("z_call", "z_put", "z_net"))
    assert np.allclose(zn, zc + zp)
    assert (zc > 0).all() and (zp < 0).all()             # cada lado con su signo
    assert (zn > 0).any() and (zn < 0).any()             # el neto cambia de signo
    assert d["dte"] == [7, 14, 21]
    assert d["totals"]["net"] == pytest.approx(d["totals"]["call"] + d["totals"]["put"])

    main._CACHE.clear()
    dd = main.delta_surface("QQQ", kind="net", exp=3, window=10, v=2, convention="dealer")
    assert dd["dex_convention"] == "dealer"
    assert "dex_dealer_sign" in dd["meta"]["estimated"]  # la estimación se declara


def test_delta_surface_depende_de_los_datos_de_cada_activo(monkeypatch, fijo):
    # Mismo spot relativo pero OI invertido → superficies distintas (no un modelo fijo).
    chains = {"QQQ": _chain(600.0, fijo, call_heavy_above=True),
              "GLD": _chain(250.0, fijo, call_heavy_above=False)}
    monkeypatch.setattr(main, "_options", _fake_options({"QQQ": 600.0, "GLD": 250.0}, chains))
    a = np.array(main.delta_surface("QQQ", kind="net", exp=3, window=10, v=2)["z"], dtype=float)
    b = np.array(main.delta_surface("GLD", kind="net", exp=3, window=10, v=2)["z"], dtype=float)
    na, nb = a / np.abs(a).max(), b / np.abs(b).max()
    assert not np.allclose(na, nb, atol=0.05)


def test_gex_heatmap_celdas_vacias_son_null(monkeypatch, fijo):
    ch = _chain(600.0, fijo)
    first_exp = ch["expiry"].min()
    hole = ch[(ch["expiry"] == first_exp) & (ch["strike"] == ch["strike"].max())].index
    ch = ch.drop(hole)                                   # sin contratos en esa celda
    monkeypatch.setattr(main, "_options", _fake_options({"QQQ": 600.0}, {"QQQ": ch}))
    d = main.gex_heatmap("QQQ", window=10, exp=3)
    i = d["strikes"].index(max(d["strikes"]))
    assert d["z_gex"][i][0] is None and d["z_dex"][i][0] is None
    assert d["dex_convention"] == "oi_net" and "units" in d


def test_options_excluye_el_vencimiento_ya_cerrado(monkeypatch):
    asof = _utc("2026-12-02 17:00")                     # tras el cierre
    monkeypatch.setattr(timeutil, "now_utc", lambda: asof)
    today = timeutil.today_ny(asof)
    rows = []
    for exp in (today, today + pd.Timedelta(days=1), today + pd.Timedelta(days=2)):
        for k in np.arange(590, 611, 1.0):
            for typ in ("call", "put"):
                rows.append({"strike": k, "expiry": exp, "type": typ, "oi": 500.0, "iv": 0.2,
                             "bid": 1.0, "ask": 1.2, "last": 1.1, "volume": 10.0})
    chain = pd.DataFrame(rows)
    asked = {}

    def fake_chain(und, max_expiries=4, spot=None, strike_pct=None):
        asked["n"] = max_expiries
        return chain.copy()

    monkeypatch.setattr(main.pdata, "spot_info", lambda und: {"price": 600.0, "source": "aggregates"})
    monkeypatch.setattr(main.pdata, "option_chain", fake_chain)
    token = main._META.set({"warnings": [], "estimated": {}})
    try:
        oc = main._options("QQQ", max_expiries=2)
        warns = main._META.get()["warnings"]
    finally:
        main._META.reset(token)
    assert asked["n"] == 3                               # pidió uno más por el cierre
    exps = sorted(pd.to_datetime(oc.chain["expiry"]).unique())
    assert pd.Timestamp(exps[0]) == today + pd.Timedelta(days=1)
    assert len(exps) == 2
    assert any("ya cerró" in w for w in warns)
