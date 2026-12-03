"""Entregable 7 — Order Flow ESTIMADO (versión gratuita, BVC sobre velas de 1 min).

Propiedades del método de Easley, López de Prado y O'Hara (2012):
compra + venta = volumen; precio plano → 50/50; vela alcista fuerte → mayoría
compradora; σ solo con velas anteriores; CVD por sesión; footprint que
conserva el volumen; imbalances y apilados; nada se presenta como real.
"""

import math

import numpy as np
import pandas as pd
import pytest

from api import main
from profitlab import orderflow as of


def _bars(closes, day="2026-12-02", vol=1000.0, start="09:30"):
    t0 = pd.Timestamp(f"{day} {start}")
    c = np.asarray(closes, dtype=float)
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"ts": [t0 + pd.Timedelta(minutes=i) for i in range(len(c))],
                         "open": o, "high": np.maximum(o, c) + 0.05, "low": np.minimum(o, c) - 0.05,
                         "close": c, "volume": vol})


def _walk(n, seed=1, day="2026-12-02"):
    rng = np.random.default_rng(seed)
    return _bars(600 + np.cumsum(rng.normal(0, 0.2, n)), day=day)


def test_compra_mas_venta_es_el_volumen_y_bvc_coincide_con_phi():
    b = of.classify(_walk(120))
    assert np.allclose(b["buy"] + b["sell"], b["volume"])
    dp = b["close"].diff()
    sig = dp.shift(1).rolling(of.SIGMA_WIN, min_periods=20).std(ddof=1)
    i = 80
    z = dp.iloc[i] / sig.iloc[i]
    assert b["buy"].iloc[i] == pytest.approx(1000 * 0.5 * (1 + math.erf(z / math.sqrt(2))))


def test_sin_sigma_previa_reparte_50_50_y_lo_declara():
    b = of.classify(_walk(30))
    assert not b["warm"].iloc[:21].any()
    assert np.allclose(b.loc[~b["warm"], "buy"], 500.0)


def test_vela_alcista_fuerte_es_compradora_y_bajista_vendedora():
    c = list(600 + np.cumsum(np.random.default_rng(3).normal(0, 0.1, 60)))
    c += [c[-1] + 1.0, c[-1] + 1.0 - 2.0]
    b = of.classify(_bars(c))
    assert b["buy"].iloc[-2] > 0.99 * 1000 and b["sell"].iloc[-1] > 0.99 * 1000


def test_sigma_sin_mirar_al_futuro():
    base = _walk(100)
    a = of.classify(base)
    fut = pd.concat([base, _walk(30, seed=9).assign(ts=lambda d: d["ts"] + pd.Timedelta(minutes=100))])
    b = of.classify(fut.reset_index(drop=True))
    assert np.allclose(a["buy"], b["buy"].iloc[:100])


def test_cvd_se_reinicia_cada_sesion():
    two = pd.concat([_walk(50, day="2026-12-01"), _walk(50, seed=2, day="2026-12-02")]).reset_index(drop=True)
    b = of.classify(two)
    d2 = b[b["ts"].dt.day == 2]
    assert d2["cvd"].iloc[0] == pytest.approx(d2["delta"].iloc[0])
    assert d2["cvd"].iloc[-1] == pytest.approx(d2["delta"].sum())


def test_footprint_conserva_el_volumen():
    b = of.classify(_walk(90))
    fp = of.footprint(b, 15)
    assert len(fp["times"]) == 6
    assert fp["buy"].sum() == pytest.approx(b["buy"].sum())
    assert fp["sell"].sum() == pytest.approx(b["sell"].sum())
    assert np.allclose(fp["buy"].sum(axis=1), b.groupby(b["ts"].dt.floor("15min"))["buy"].sum().to_numpy())


def test_imbalances_y_apilados():
    fp = {"times": [pd.Timestamp("2026-12-02 10:00")], "prices": [1.0, 2.0, 3.0, 4.0],
          "buy": np.array([[900.0, 800.0, 700.0, 100.0]]), "sell": np.array([[100.0, 100.0, 100.0, 100.0]])}
    imb, st = of.imbalances(fp, ratio=3.0)
    assert [r["price"] for r in imb] == [1.0, 2.0, 3.0] and all(r["side"] == "buy" for r in imb)
    assert st == [{"t": fp["times"][0], "side": "buy", "low": 1.0, "high": 3.0, "rows": 3}]


def test_divergencia_precio_cvd():
    s = pd.DataFrame({"close": np.linspace(100, 101, 30), "cvd": np.linspace(0, -500, 30)})
    assert of.divergence(s) == "bajista"
    s["cvd"] = np.linspace(0, 500, 30)
    assert of.divergence(s) is None


def test_endpoint_estimado_y_declarado(monkeypatch):
    main._CACHE.clear()
    raw = pd.concat([_walk(390, seed=5, day="2026-12-01"), _walk(120, seed=6, day="2026-12-02")]).reset_index(drop=True)
    monkeypatch.setattr(main, "_intraday_bars_fallback", lambda *a, **k: raw)
    monkeypatch.setattr(main, "_check_fresh", lambda b: None)
    monkeypatch.setattr(main, "_cfd_safe", lambda *a: None)
    d = main.orderflow("QQQ", bucket=15, ratio=3.0)
    assert d["session"] == "2026-12-02" and d["method"] == "bvc"
    assert "order_flow" in d["meta"]["estimated"]
    assert len(d["bars"]["t"]) == 120                         # solo la última sesión
    assert d["totals"]["volume"] == pytest.approx(120 * 1000)
    assert d["bars"]["cvd"][-1] == pytest.approx(d["totals"]["delta"])
    assert len(d["footprint"]["times"]) == 8
    main._CACHE.clear()
