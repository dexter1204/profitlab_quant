"""Entregable 8 — Quant Analytics Engine contra scipy/statsmodels.

Cierres REALES de QQQ y SPY (5 años, yfinance) congelados en
tests/fixtures/quant_engine_ref.json; la referencia la calcula
tests/fixtures/gen_quant_engine_ref.py con scipy 1.18 / statsmodels 0.15.
"""

import json
import os

import numpy as np
import pandas as pd
import pytest

from api import main
from profitlab import quant_engine as qe

FX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "quant_engine_ref.json")))
REF = FX["ref"]


def _ser(t):
    return pd.Series(FX["closes"][t]).rename(index=pd.Timestamp).sort_index()


QQQ, SPY = _ser("QQQ"), _ser("SPY")


def test_chi2_sin_scipy():
    for x, k, p in REF["chi2_sf"]:
        assert qe.chi2_sf(x, k) == pytest.approx(p, rel=1e-9, abs=1e-300)


def test_estadistica_igual_que_scipy_y_statsmodels():
    d = qe.describe(QQQ)
    assert d["n"] == REF["n"]
    for k in ("skew", "kurt_excess", "jarque_bera", "ljung_box", "ljung_box_p", "var95", "var99", "vol_ann"):
        assert d[k] == pytest.approx(REF[k], rel=1e-9, abs=1e-12), k
    assert d["jarque_bera_p"] == pytest.approx(REF["jarque_bera_p"], rel=1e-6)
    assert np.allclose(d["acf"], REF["acf"], rtol=1e-9, atol=1e-12)
    assert d["cvar95"] >= d["var95"] and d["cvar99"] >= d["var99"]


def test_drawdown_y_sharpe():
    dd = qe.drawdown(QQQ)
    assert dd["max_dd"] == pytest.approx(REF["max_dd"], rel=1e-12)
    assert dd["trough"].strftime("%Y-%m-%d") == REF["trough"]
    assert dd["peak"] < dd["trough"]
    p = qe.performance(QQQ)
    assert p["sharpe"] == pytest.approx(REF["sharpe"], rel=1e-9)
    assert p["max_dd"] == dd["max_dd"]
    assert p["calmar"] == pytest.approx(p["cagr"] / abs(dd["max_dd"]))


def test_beta_movil_igual_que_ols():
    ro = qe.rolling(QQQ, SPY)
    assert ro["beta"].iloc[-1] == pytest.approx(REF["beta63_last"], rel=1e-8)
    assert -1 <= ro["corr"].dropna().min() and ro["corr"].dropna().max() <= 1


def test_regimenes_sin_mirar_al_futuro():
    reg = qe.regimes(QQQ)
    cut = QQQ.index[800]
    reg_cut = qe.regimes(QQQ.loc[:cut])
    # El régimen de un día no cambia al añadir datos POSTERIORES.
    common = reg_cut.index
    assert (reg.loc[common, "vol"].fillna("-") == reg_cut["vol"].fillna("-")).all()
    assert (reg.loc[common, "trend"].fillna("-") == reg_cut["trend"].fillna("-")).all()
    assert reg["vol"].iloc[:252].isna().all()                     # calentamiento declarado
    sh = qe.regime_share(reg)
    assert sum(sh["vol"].values()) == pytest.approx(1.0)


def test_rendimiento_condicional_coherente():
    reg = qe.regimes(QQQ)
    rows = qe.conditional_forward(reg, horizons=(5,))
    vol = [r for r in rows if r["kind"] == "vol"]
    n_def = int(reg["vol"].notna().sum())
    assert sum(r["n"] for r in vol) == n_def - 5      # los últimos 5 días no tienen futuro
    alta = next(r for r in vol if r["regime"] == "alta")
    sel = reg.index[(reg["vol"] == "alta")]
    fwd = (QQQ.shift(-5) / QQQ - 1).loc[sel].dropna()
    assert alta["mean"] == pytest.approx(fwd.mean())
    assert alta["n_indep"] == alta["n"] // 5


def test_estacionalidad_e_histograma():
    se = qe.seasonality(QQQ)
    assert sum(w["n"] for w in se["weekday"]) == len(QQQ) - 1
    h = qe.histogram(QQQ, bins=40)
    assert sum(h["counts"]) == REF["n"]
    assert sum(h["normal"]) == pytest.approx(REF["n"], rel=0.02)


def test_datos_insuficientes():
    with pytest.raises(ValueError):
        qe.describe(QQQ.iloc[:20])


def test_endpoint(monkeypatch):
    main._CACHE.clear()
    monkeypatch.setattr(main, "_quant_closes", lambda sym, period: QQQ if sym != "SPY" else SPY)
    d = main.quant_stats("QQQ", period="5y", benchmark="SPY")
    assert d["stats"]["n"] == REF["n"]
    assert d["performance"]["sharpe"] == pytest.approx(REF["sharpe"], rel=1e-9)
    assert d["regime"]["current"]["vol"] in qe.VOL_REGIMES
    assert len(d["series"]["date"]) == len(d["series"]["drawdown"]) == len(QQQ)
    assert d["series"]["beta"][-1] == pytest.approx(REF["beta63_last"], rel=1e-8)
    main._CACHE.clear()
