"""Backtesting del Trading Terminal (profitlab/backtest, api/backtest.py).

Sin red: velas sintéticas hechas a mano para la ejecución y las métricas, las
velas reales congeladas de tests/fixtures/backtest_indicators_ref.json (con los
valores de TA-Lib 0.8.3) para los indicadores, y un proveedor FALSO para la API.
"""

import base64
import copy
import hashlib
import hmac
import json
import math
import re
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from api import aula, main
from api import backtest as bapi
from profitlab import backtest as bt
from profitlab import terminal_data as td
from profitlab.backtest import engine as eng
from profitlab.backtest import indicators as ti
from profitlab.backtest import metrics as mt
from profitlab.backtest import sizing as sz
from profitlab.backtest.spec import SpecError, parse_request, parse_strategy

FIX = json.loads((Path(__file__).parent / "fixtures" / "backtest_indicators_ref.json").read_text())
TFS = tuple(td.TIMEFRAMES)
DAY = 86400
T0 = 1_767_225_600            # 2026-01-01 00:00 (hora de pared)


# ════════════════════════════════════════════════════════════════════════════
# Utilidades
# ════════════════════════════════════════════════════════════════════════════
def rows(ohlc, t0=T0, step=DAY, vol=0.0):
    """[(o, h, l, c), …] → velas del motor."""
    return [{"time": t0 + k * step, "open": o, "high": h, "low": lo, "close": c, "volume": vol}
            for k, (o, h, lo, c) in enumerate(ohlc)]


def bars(ohlc, **kw):
    return eng.Bars.from_rows(rows(ohlc, **kw))


def flat(n, px=100.0):
    return [(px, px + 0.5, px - 0.5, px)] * n


def strat(**over):
    """Estrategia mínima: compra cuando el cierre supera un umbral."""
    base = {"name": "t", "direction": "long", "indicators": [],
            "entry_long": {"logic": "and", "rules": [{"left": {"price": "close"}, "op": ">", "right": {"value": 1e8}}]},
            "stop": {"type": "price", "value": 2.0}, "target": {"type": "none"}}
    base.update(over)
    return parse_strategy(base)


def account(spec=None, capital=10000.0, sizing=None, spread=0.0, comm=0.0, slip=0.0, conv=None):
    spec = spec or sz.ContractSpec("TEST", 1.0, 1.0, 1.0, None, None, "USD", 2, False)
    return eng.Account(capital, sizing or {"mode": "fixed", "lots": 1.0}, spec, conv or sz.Converter("same"),
                       eng.Costs(spread, comm, slip))


def sim_with(ohlc, entries_long=(), entries_short=(), exits_long=(), s=None, acc=None, start=0, **kw):
    """Simula con señales puestas a mano (índices de las velas de la SEÑAL)."""
    b = bars(ohlc)
    n = len(b)
    s = s or strat(**kw)
    sig = eng.build_signals(b, s)
    for arr, idx in ((sig.entry_long, entries_long), (sig.entry_short, entries_short), (sig.exit_long, exits_long)):
        arr[:] = False
        for i in idx:
            arr[i] = True
    return eng.simulate(b, sig, s, acc or account(), start, n), b


# ════════════════════════════════════════════════════════════════════════════
# Indicadores contra TA-Lib
# ════════════════════════════════════════════════════════════════════════════
def _same(name, got, want, tol=1e-6, start=0):
    want = np.asarray([np.nan if w is None else w for w in want], dtype=float)
    assert len(got) == len(want), name
    for i in range(start, len(want)):
        g, w = got[i], want[i]
        if np.isnan(w):
            assert np.isnan(g), f"{name}[{i}]: {g} debería ser nulo"
        else:
            assert abs(g - w) <= tol * max(1.0, abs(w)), f"{name}[{i}]: {g} vs TA-Lib {w}"


@pytest.mark.parametrize("which", ["daily", "intraday"])
def test_indicadores_igual_que_talib(which):
    S = FIX["sets"][which]
    a = np.asarray(S["bars"], dtype=float)
    t, o, h, lo, c, v = (a[:, k] for k in range(6))
    R = S["ref"]
    _same("SMA20", ti.sma(c, 20), R["sma20"])
    _same("EMA20", ti.ema(c, 20), R["ema20"])
    _same("RSI14", ti.rsi(c, 14), R["rsi14"])
    _same("ATR14", ti.atr(h, lo, c, 14), R["atr14"])
    d = ti.donchian(h, lo, 20)
    _same("Donchian sup (MAX)", d["upper"], R["max_high20"], tol=0)
    _same("Donchian inf (MIN)", d["lower"], R["min_low20"], tol=0)
    m = ti.macd(c, 12, 26, 9)
    for k in ("macd", "signal", "hist"):
        _same(f"MACD {k}", m[k], R["macd"][k], start=120)     # igual que el terminal: tras converger
    bb = ti.bollinger(c, 20, 2.0)
    for k, rk in (("upper", "upper"), ("middle", "mid"), ("lower", "lower")):
        _same(f"BB {k}", bb[k], R["bb20_2.0"][rk])
    if which == "intraday":
        _same("VWAP", ti.vwap(t.astype(np.int64), (h + lo + c) / 3, v), R["vwap_hlc3"], tol=1e-10)


def test_indicadores_son_causales():
    """Cortar el futuro no cambia ningún valor pasado (requisito para no mirar el futuro)."""
    a = np.asarray(FIX["sets"]["daily"]["bars"], dtype=float)
    _t, o, h, lo, c, _v = (a[:, k] for k in range(6))
    k = 150
    pairs = [(ti.ema(c, 20), ti.ema(c[:k], 20)), (ti.rsi(c, 14), ti.rsi(c[:k], 14)),
             (ti.atr(h, lo, c, 14), ti.atr(h[:k], lo[:k], c[:k], 14)),
             (ti.donchian(h, lo, 20)["upper"], ti.donchian(h[:k], lo[:k], 20)["upper"]),
             (ti.macd(c, 12, 26, 9)["signal"], ti.macd(c[:k], 12, 26, 9)["signal"]),
             (ti.bollinger(c, 20, 2)["lower"], ti.bollinger(c[:k], 20, 2)["lower"])]
    for full, cut in pairs:
        np.testing.assert_array_equal(full[:k], cut)


# ════════════════════════════════════════════════════════════════════════════
# Métricas (casos hechos a mano)
# ════════════════════════════════════════════════════════════════════════════
def _tr(pnl, r=None, bars_=1):
    return {"pnl": pnl, "r": r, "bars": bars_, "commission": 0.0}


def test_metricas_a_mano():
    # Capital 1000; operaciones +100, −50, +200, −50, −50 → equity 1100, 1050, 1250, 1200, 1150.
    trades = [_tr(100, 2.0), _tr(-50, -1.0), _tr(200, 4.0), _tr(-50, -1.0), _tr(-50, -1.0)]
    eq = np.array([1100, 1050, 1250, 1200, 1150], dtype=float)
    m = mt.summarize(trades, eq, np.arange(5) * DAY, 1000.0, 252, True)
    assert m["trades"] == 5 and m["net_profit"] == 150 and m["return_pct"] == pytest.approx(15.0)
    # Pico 1250 → 1150: 100 USD = 8 % (mayor que 1100 → 1050 = 50 / 4,55 %).
    assert m["max_drawdown"] == pytest.approx(100.0) and m["max_drawdown_pct"] == pytest.approx(8.0)
    assert m["profit_factor"] == pytest.approx(300 / 150)          # 2,0
    assert m["win_rate"] == pytest.approx(40.0) and (m["wins"], m["losses"]) == (2, 3)
    assert m["avg_win"] == pytest.approx(150.0) and m["avg_loss"] == pytest.approx(-50.0)
    assert m["expectancy"] == pytest.approx(30.0)                   # 150 / 5
    assert m["expectancy_r"] == pytest.approx(0.6)                  # (2 − 1 + 4 − 1 − 1) / 5
    assert (m["max_win_streak"], m["max_loss_streak"]) == (1, 2)
    assert m["sharpe"] is None and "30" in m["sharpe_note"]        # 5 días < 30


def test_profit_factor_sin_perdidas_y_rachas_con_cero():
    m = mt.summarize([_tr(10), _tr(0), _tr(5)], np.array([1010, 1010, 1015.0]), np.arange(3) * DAY, 1000.0, 252, True)
    assert m["profit_factor"] is None and m["profit_factor_inf"] is True
    assert m["win_rate"] == pytest.approx(200 / 3)                  # el 0 no gana
    assert (m["max_win_streak"], m["max_loss_streak"]) == (1, 0)    # el 0 corta la racha
    vacio = mt.summarize([], np.array([1000.0]), np.array([0]), 1000.0, 252, True)
    assert vacio["trades"] == 0 and vacio["win_rate"] is None and vacio["expectancy"] is None


def test_drawdown_desde_el_capital_inicial():
    dd, pct = mt.drawdown(np.array([900.0, 950.0, 800.0]), 1000.0)
    assert dd == pytest.approx(200.0) and pct == pytest.approx(20.0)


def test_sharpe_diario_anualizado():
    # 40 días alternando +1 % y −0,5 %: Sharpe = media/desv(ddof 1)·√252 calculado a mano.
    rets = [0.01 if k % 2 == 0 else -0.005 for k in range(40)]
    eq = 1000.0 * np.cumprod(1 + np.array(rets))
    times = np.arange(40) * DAY + 3600
    sh, note, n = mt.sharpe(times, eq, 1000.0, 252, True)
    mean = sum(rets) / 40
    sd = math.sqrt(sum((x - mean) ** 2 for x in rets) / 39)
    assert n == 40 and note is None and sh == pytest.approx(mean / sd * math.sqrt(252), rel=1e-9)
    # Varias velas por día: cuenta el último valor de cada día.
    t2 = np.repeat(times, 3) + np.tile([0, 60, 120], 40)
    e2 = np.repeat(eq, 3)
    assert mt.sharpe(t2, e2, 1000.0, 252, True)[0] == pytest.approx(sh, rel=1e-9)
    assert mt.sharpe(times[:20], eq[:20], 1000.0, 252, True)[0] is None      # pocos datos
    assert mt.sharpe(times, eq, 1000.0, 252, False)[0] is None               # semanal/mensual


def test_histograma_de_r():
    h = mt.r_histogram([-1.0, -1.0, -0.2, 0.4, 2.0, 2.3, 25.0])
    assert h[0]["from"] == -1.0 and h[-1]["to"] == 10.0 and h[-1]["open_high"]
    assert sum(x["count"] for x in h) == 7
    get = lambda v: next(x["count"] for x in h if x["from"] <= v < x["to"])  # noqa: E731
    assert get(-1.0) == 2 and get(2.0) == 2 and get(9.9) == 1           # 25 R cae en el último cubo
    assert mt.r_histogram([]) == []


# ════════════════════════════════════════════════════════════════════════════
# Ejecución: sin look-ahead, stop/objetivo, costes
# ════════════════════════════════════════════════════════════════════════════
def test_entrada_a_la_apertura_siguiente_no_al_cierre_de_la_senal():
    """Falla si el motor usara el cierre de la vela t (la de la señal) para entrar en t."""
    ohlc = flat(10)
    ohlc[4] = (100.0, 111.0, 99.0, 110.0)     # vela de la señal: cierra en 110
    ohlc[5] = (105.0, 106.0, 104.0, 105.5)    # la siguiente abre en 105
    res, b = sim_with(ohlc, entries_long=[4], stop={"type": "price", "value": 50.0})
    t = res.trades[0]
    assert t["entry_index"] == 5 and t["entry_price"] == 105.0
    assert t["entry_price"] != b.c[4]


def test_senales_reales_sin_mirar_el_futuro():
    """La regla «cierre > 105» se cumple en la vela 4 → entra en la 5 a su apertura."""
    ohlc = flat(10)
    ohlc[4] = (100.0, 111.0, 99.0, 110.0)
    ohlc[5] = (105.0, 106.0, 104.0, 105.5)
    s = strat(entry_long={"logic": "and", "rules": [{"left": {"price": "close"}, "op": ">", "right": {"value": 105}}]},
              stop={"type": "price", "value": 50.0}, max_bars=1)
    b = bars(ohlc)
    res = eng.simulate(b, eng.build_signals(b, s), s, account(), 0, len(b))
    assert res.trades[0]["entry_index"] == 5 and res.trades[0]["entry_price"] == 105.0


def test_futuro_alterado_no_cambia_el_pasado():
    """Con la estrategia real (cruce de medias), alterar las velas posteriores a k no
    cambia ninguna operación que se cerró antes de k."""
    a = np.asarray(FIX["sets"]["daily"]["bars"], dtype=float)
    base = [{"time": int(r[0]), "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5]} for r in a]
    s = parse_strategy(bt.templates()[0]["strategy"])
    acc = account(sz.ContractSpec("SPY", 1.0, 1.0, 1.0, None, None, "USD", 2, True), sizing={"mode": "risk", "risk_pct": 1})

    def run(rws):
        b = eng.Bars.from_rows(rws)
        return eng.simulate(b, eng.build_signals(b, s), s, acc, 0, len(b)).trades

    full = run(base)
    k = 180
    alt = copy.deepcopy(base)
    rng = np.random.default_rng(7)
    for r in alt[k:]:
        f = float(rng.uniform(0.7, 1.3))
        r.update(open=r["open"] * f, high=r["high"] * f * 1.05, low=r["low"] * f * 0.95, close=r["close"] * f)
    changed = run(alt)
    before = [t for t in full if t["exit_index"] < k]
    assert before and before == [t for t in changed if t["exit_index"] < k]
    # Y cortar los datos en k da las mismas operaciones cerradas antes de k−1.
    cut = run(base[:k])
    assert [t for t in cut if t["exit_index"] < k - 1] == [t for t in full if t["exit_index"] < k - 1]


def test_stop_y_objetivo_en_la_misma_vela_gana_el_stop():
    ohlc = flat(8)
    ohlc[3] = (100.0, 110.0, 90.0, 100.0)     # toca stop (98) y objetivo (104) en la misma vela
    res, _ = sim_with(ohlc, entries_long=[1], stop={"type": "price", "value": 2.0}, target={"type": "r", "value": 2})
    t = res.trades[0]
    assert t["reason"] == "stop" and t["exit_index"] == 3 and t["exit_price"] == pytest.approx(98.0)
    assert t["r"] == pytest.approx(-1.0) and t["tp"] == pytest.approx(104.0)


def test_objetivo_intravela_y_hueco_en_el_stop():
    ohlc = flat(8)
    ohlc[3] = (100.0, 105.0, 99.0, 104.0)     # solo el objetivo (104)
    res, _ = sim_with(ohlc, entries_long=[1], target={"type": "r", "value": 2})
    t = res.trades[0]
    assert (t["reason"], t["exit_price"], t["r"]) == ("objetivo", pytest.approx(104.0), pytest.approx(2.0))
    assert t["mfe"] == pytest.approx(4.0) and t["mae"] == pytest.approx(1.0)
    gap = flat(8)
    gap[3] = (95.0, 96.0, 94.0, 95.0)         # abre por debajo del stop (98): sale a la apertura
    res, _ = sim_with(gap, entries_long=[1])
    t = res.trades[0]
    assert t["reason"] == "stop" and t["exit_at"] == "open" and t["exit_price"] == 95.0
    assert t["r"] == pytest.approx(-2.5)      # (95 − 100) / 2


def test_costes_spread_deslizamiento_y_comision():
    # Spread 0,4 (medio 0,2), deslizamiento 0,1, comisión 7 por lote, 2 lotes, contrato 1.
    acc = account(sizing={"mode": "fixed", "lots": 2.0}, spread=0.4, slip=0.1, comm=7.0)
    ohlc = flat(8)
    ohlc[3] = (100.0, 101.0, 90.0, 95.0)      # salta el stop
    res, _ = sim_with(ohlc, entries_long=[1], acc=acc)
    t = res.trades[0]
    # Entrada 100 + 0,2 + 0,1 = 100,3; stop 98,3; salida 98,3 − 0,3 = 98,0.
    assert t["entry_price"] == pytest.approx(100.3) and t["sl"] == pytest.approx(98.3)
    assert t["exit_price"] == pytest.approx(98.0)
    # P&L = 2 × (98 − 100,3) − 2 × 7 = −4,6 − 14 = −18,6; riesgo = 2 × (2,3 + 7) = 18,6 → −1 R.
    assert t["pnl"] == pytest.approx(-18.6) and t["risk"] == pytest.approx(18.6) and t["r"] == pytest.approx(-1.0)
    assert t["commission"] == pytest.approx(14.0)
    # Objetivo = orden limitada: sin deslizamiento, sí medio spread. Corto simétrico.
    ohlc = flat(8)
    ohlc[3] = (100.0, 101.0, 80.0, 90.0)
    s = strat(direction="short", entry_short={"logic": "and", "rules": [{"left": {"price": "close"}, "op": "<", "right": {"value": -1}}]},
              entry_long=None, target={"type": "price", "value": 5.0})
    res, _ = sim_with(ohlc, entries_short=[1], s=s, acc=acc)
    t = res.trades[0]
    assert t["entry_price"] == pytest.approx(99.7) and t["tp"] == pytest.approx(94.7)
    assert t["exit_price"] == pytest.approx(94.9) and t["reason"] == "objetivo"
    assert t["pnl"] == pytest.approx(2 * (99.7 - 94.9) - 14)


def test_trailing_solo_a_favor_y_desde_la_vela_siguiente():
    ohlc = [(100, 100.5, 99.5, 100)] * 3 + [(100, 106, 99.5, 105), (105, 106, 103.5, 104), (104, 104.5, 100, 101)] + flat(3, 101)
    s = strat(stop={"type": "none"}, trailing={"type": "price", "value": 3.0})
    res, _ = sim_with(ohlc, entries_long=[1], s=s)
    t = res.trades[0]
    # Entra en 2 (100); stop inicial 97. Vela 3 máx 106 → stop 103 desde la 4. La 4 baja a 103,5:
    # no salta (103 < 103,5). La 5 baja a 100 → salta el trailing en 103.
    assert t["stops"] == [(2, 97.0), (3, 97.5), (4, 103.0)]
    assert all(b2[1] >= b1[1] for b1, b2 in zip(t["stops"], t["stops"][1:]))
    assert (t["reason"], t["exit_index"], t["exit_price"]) == ("trailing", 5, pytest.approx(103.0))


def test_salida_por_tiempo_y_vuelta_por_senal_contraria():
    res, _ = sim_with(flat(12), entries_long=[1], stop={"type": "price", "value": 50.0}, max_bars=3)
    t = res.trades[0]
    assert (t["entry_index"], t["exit_index"], t["reason"], t["exit_at"]) == (2, 5, "tiempo", "open")
    s = strat(direction="both", entry_short={"logic": "and", "rules": [{"left": {"price": "close"}, "op": "<", "right": {"value": -1}}]},
              stop={"type": "price", "value": 50.0})
    res, _ = sim_with(flat(12), entries_long=[1], entries_short=[4], s=s)
    a, b2 = res.trades
    assert (a["side"], a["exit_index"], a["reason"]) == ("long", 5, "señal contraria")
    assert (b2["side"], b2["entry_index"], b2["reason"]) == ("short", 5, "fin de datos")
    # Señal larga y corta a la vez: no se entra.
    res, _ = sim_with(flat(12), entries_long=[3], entries_short=[3], s=s)
    assert res.trades == []


def test_equity_marcada_a_mercado_y_cierre_final():
    ohlc = flat(6)
    ohlc[3] = (100.0, 103.0, 99.0, 102.0)
    res, _ = sim_with(ohlc, entries_long=[1], stop={"type": "price", "value": 10.0})
    assert res.equity[2] == pytest.approx(10000.0) and res.equity[3] == pytest.approx(10002.0)
    t = res.trades[-1]
    assert t["reason"] == "fin de datos" and t["exit_at"] == "close" and res.equity[-1] == pytest.approx(10000 + t["pnl"])


def test_determinista():
    a = np.asarray(FIX["sets"]["daily"]["bars"], dtype=float)
    rws = [{"time": int(r[0]), "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5]} for r in a]
    req = parse_request(_req("SPY", "1D", strategy=bt.templates()[1]["strategy"]), TFS)
    inst = {"symbol": "SPY", "cls": "etf", "decimals": 2, "hasVolume": True, "session": "rth"}
    assert bt.run(rws, inst, req, DAY) == bt.run(rws, inst, req, DAY)


# ════════════════════════════════════════════════════════════════════════════
# Tamaño de posición (réplica de api/lib/lotsize.php)
# ════════════════════════════════════════════════════════════════════════════
def _lots(symbol, cls, entry, sl, risk_pct=1.0, balance=10000.0, dec=5, **ov):
    spec = sz.with_overrides(sz.default_spec(symbol, cls, dec), **ov)
    conv = sz.Converter(sz.conversion_mode(spec), ov.get("rate"))
    side = 1 if sl < entry else -1
    return sz.size_by_risk(balance * risk_pct / 100, abs(entry - sl), sl, spec, conv, 0.0)


def test_lotaje_igual_que_el_motor_del_aula():
    assert _lots("EURUSD", "forex", 1.10000, 1.09500).lots == 0.2           # caso 1: ¡no 0.19!
    assert _lots("USDJPY", "forex", 150.0, 149.5, dec=3).lots == 0.29       # caso 2d (base = cuenta)
    assert _lots("USDCAD", "forex", 1.35, 1.345).lots == 0.26               # caso 2e
    assert _lots("XAUUSD", "metales", 2000.0, 1990.0, dec=2).lots == 0.1    # caso 3 (100 oz)
    assert _lots("XAUUSD", "metales", 2000.0, 1900.0, dec=2).lots == 0.01   # caso 12
    assert _lots("XAUUSD", "metales", 2000.0, 1800.0, dec=2).below_min      # bajo el mínimo → no se toma
    base = dict(vol_min=0.1, vol_step=0.1)
    assert _lots("NAS100", "indices", 18000, 17950, dec=2, contract=1, **base).lots == 2.0   # caso 4b
    assert _lots("NAS100", "indices", 18000, 17950, dec=2, contract=10, **base).lots == 0.2
    for pct, want in ((0.5, 0.1), (1, 0.2), (2, 0.4)):                        # casos 13-15
        assert _lots("EURUSD", "forex", 1.1, 1.095, risk_pct=pct).lots == want
    assert sz.floor_step(0.137, 0.01) == 0.13 and sz.floor_step(0.137, 0.1) == 0.1     # caso 8
    assert 0.7 / 0.1 < 7 and sz.floor_step(0.7, 0.1) == 0.7          # 6,9999… no baja a 0,6


def test_contratos_por_defecto_y_conversion():
    assert sz.default_spec("EURUSD", "forex", 5).contract == 100000
    assert sz.default_spec("XAUUSD", "metales", 2).contract == 100
    assert sz.default_spec("XAGUSD", "metales", 3).contract == 5000
    for s, c in (("NAS100", "indices"), ("BTCUSD", "cripto"), ("WTI", "commodities"), ("XPTUSD", "metales"), ("ES", "futuros")):
        assert sz.default_spec(s, c, 2).contract is None, s           # depende del broker: no se inventa
    assert sz.default_spec("AAPL", "acciones", 2).contract == 1
    assert sz.conversion_mode(sz.default_spec("USDJPY", "forex", 3)) == "inverse"
    assert sz.conversion_mode(sz.default_spec("EURGBP", "forex", 5)) == "rate"
    assert sz.conversion_mode(sz.default_spec("GER40", "indices", 2)) == "rate"
    with pytest.raises(ValueError):
        sz.Converter("rate", None)


def test_backtest_sin_contrato_de_indice_lo_pide():
    req = parse_request(_req("NAS100", "1D"), TFS)
    with pytest.raises(SpecError, match="contrato"):
        bt.run(rows(flat(60)), {"symbol": "NAS100", "cls": "indices", "decimals": 2}, req, DAY)
    req = parse_request(_req("NAS100", "1D", contract={"contract": 1, "vol_min": 0.1, "vol_step": 0.1}), TFS)
    assert bt.run(rows(flat(60)), {"symbol": "NAS100", "cls": "indices", "decimals": 2}, req, DAY)["account"]["spec"]["contract"] == 1
    req = parse_request(_req("EURGBP", "1D"), TFS)
    with pytest.raises(SpecError, match="USD"):
        bt.run(rows(flat(60, 0.85)), {"symbol": "EURGBP", "cls": "forex", "decimals": 5}, req, DAY)


def test_tamano_por_riesgo_en_la_simulacion():
    # EURUSD, 1 % de 10 000, stop 0,005 → 0,20 lotes (20 000 unidades); salta el stop → −100 USD = −1 R.
    spec = sz.default_spec("EURUSD", "forex", 5)
    acc = account(spec, sizing={"mode": "risk", "risk_pct": 1.0})
    ohlc = flat(8, 1.1)
    ohlc = [(1.1, 1.1005, 1.0995, 1.1)] * 8
    ohlc[3] = (1.1, 1.1, 1.09, 1.092)
    res, _ = sim_with(ohlc, entries_long=[1], acc=acc, stop={"type": "price", "value": 0.005})
    t = res.trades[0]
    assert t["lots"] == 0.2 and t["units"] == pytest.approx(20000) and t["pnl"] == pytest.approx(-100.0)
    assert t["r"] == pytest.approx(-1.0)
    # El siguiente tamaño usa el capital realizado (9 900).
    ohlc2 = ohlc + [(1.1, 1.1005, 1.0995, 1.1)] * 6
    res, _ = sim_with(ohlc2, entries_long=[1, 8], acc=acc, stop={"type": "price", "value": 0.005})
    assert res.trades[1]["lots"] == 0.19                               # 99 / 500 = 0,198 → 0,19


def test_omitidas_por_volumen_minimo():
    spec = sz.default_spec("XAUUSD", "metales", 2)
    acc = account(spec, capital=1000.0, sizing={"mode": "risk", "risk_pct": 1.0})
    res, _ = sim_with(flat(8, 2000.0), entries_long=[1], acc=acc, stop={"type": "price", "value": 50.0})
    # 10 USD de riesgo / (50 × 100) = 0,002 lotes < 0,01 → no se opera.
    assert res.trades == [] and res.skipped_min == 1


# ════════════════════════════════════════════════════════════════════════════
# Fuera de muestra y walk-forward
# ════════════════════════════════════════════════════════════════════════════
def _req(symbol="SPY", tf="1D", **over):
    r = {"symbol": symbol, "tf": tf, "capital": 10000, "sizing": {"mode": "risk", "risk_pct": 1},
         "costs": {"spread": 0.02, "commission_per_lot": 0, "slippage": 0.01},
         "strategy": bt.templates()[0]["strategy"]}
    r.update(over)
    return r


def _daily_rows():
    a = np.asarray(FIX["sets"]["daily"]["bars"], dtype=float)
    return [{"time": int(r[0]), "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5]} for r in a]


SPY = {"symbol": "SPY", "cls": "etf", "decimals": 2, "hasVolume": True, "session": "rth"}


def test_fuera_de_muestra_por_porcentaje_y_por_fecha():
    rws = _daily_rows()
    out = bt.run(rws, SPY, parse_request(_req(oos={"mode": "pct", "value": 30}), TFS), DAY)
    seg = out["segments"]
    k = seg["split_index"]
    assert k == round(len(rws) * 0.7)
    ins, oos = seg["in_sample"], seg["out_of_sample"]
    assert ins["bars"] + oos["bars"] == out["data"]["bars"]
    assert ins["to"] < seg["split_time"] == oos["from"]
    # Cada tramo empieza con el capital inicial y es independiente.
    assert ins["final_equity"] == pytest.approx(10000 + ins["net_profit"])
    day = time.strftime("%Y-%m-%d", time.gmtime(rws[150]["time"]))
    out2 = bt.run(rws, SPY, parse_request(_req(oos={"mode": "date", "value": day}), TFS), DAY)
    assert out2["segments"]["split_time"] == rws[150]["time"]
    with pytest.raises(SpecError):
        bt.run(rws, SPY, parse_request(_req(oos={"mode": "date", "value": "2030-01-01"}), TFS), DAY)


def test_walk_forward_y_avisos_de_sobreoptimizacion():
    out = bt.run(_daily_rows(), SPY, parse_request(_req(walk_forward={"folds": 3}), TFS), DAY)
    wf = out["walk_forward"]
    assert wf["total"] == 3 and len(wf["folds"]) == 3
    assert sum(f["bars"] for f in wf["folds"]) == out["data"]["bars"]
    codes = {w["code"] for w in out["warnings"]}
    assert "few_trades" in codes and "no_oos" in codes                 # 252 velas diarias, cruce de medias
    assert "many_params" in codes
    assert all(not re.search(r"(?i)yahoo|polygon|massive|retraso|delay", w["text"]) for w in out["warnings"])


def test_rango_de_fechas_y_calentamiento():
    rws = _daily_rows()
    d_from = time.strftime("%Y-%m-%d", time.gmtime(rws[100]["time"]))
    d_to = time.strftime("%Y-%m-%d", time.gmtime(rws[200]["time"]))
    out = bt.run(rws, SPY, parse_request(_req(**{"from": d_from, "to": d_to}), TFS), DAY)
    assert out["data"]["from"] == rws[100]["time"] and out["data"]["to"] == rws[200]["time"]
    assert out["data"]["warmup_bars"] == 100 and out["data"]["bars"] == 101
    assert len(out["timeline"]["t"]) == len(out["timeline"]["eq"]) == 101
    assert all(0 <= t["entry_index"] <= t["exit_index"] <= 100 for t in out["trades"])


# ════════════════════════════════════════════════════════════════════════════
# Validación estricta y límites
# ════════════════════════════════════════════════════════════════════════════
def test_plantillas_validas():
    ts = bt.templates()
    assert [t["key"] for t in ts] == ["ma_cross", "donchian_breakout", "rsi_reversion"]
    for t in ts:
        parse_request(_req(strategy=t["strategy"]), TFS)


@pytest.mark.parametrize("mut, msg", [
    (lambda r: r.update(hack=1), "no admitido"),
    (lambda r: r.update(tf="7m"), "tf"),
    (lambda r: r.update(symbol="../etc"), "symbol"),
    (lambda r: r.update(capital=-5), "capital"),
    (lambda r: r.update(capital=float("nan")), "capital"),
    (lambda r: r.update(capital="1000"), "capital"),
    (lambda r: r["sizing"].update(risk_pct=50), "risk_pct"),
    (lambda r: r.update(**{"from": "2026-13-01"}), "from"),
    (lambda r: r.update(**{"from": "2026-02-01", "to": "2026-01-01"}), "to"),
    (lambda r: r.update(oos={"mode": "pct", "value": 95}), "oos.value"),
    (lambda r: r.update(walk_forward={"folds": 50}), "walk_forward"),
    (lambda r: r["strategy"].update(direction="up"), "direction"),
    (lambda r: r["strategy"].update(code="import os"), "no admitido"),
    (lambda r: r["strategy"]["indicators"][0].update(type="pine"), "type"),
    (lambda r: r["strategy"]["indicators"][0].update(length=0), "length"),
    (lambda r: r["strategy"]["indicators"][0].update(length=2.5), "entero"),
    (lambda r: r["strategy"]["indicators"][0].update(id="Mal id"), "id"),
    (lambda r: r["strategy"]["indicators"].append(dict(r["strategy"]["indicators"][0])), "repetido"),
    (lambda r: r["strategy"]["indicators"].extend({"id": f"i{k}", "type": "sma"} for k in range(11)), "como mucho"),
    (lambda r: r["strategy"]["entry_long"]["rules"][0].update(op="eval"), "op"),
    (lambda r: r["strategy"]["entry_long"]["rules"][0]["left"].update(ind="nada"), "no definido"),
    (lambda r: r["strategy"]["entry_long"]["rules"][0]["left"].update(offset=-1), "offset"),
    (lambda r: r["strategy"]["entry_long"]["rules"][0]["left"].update(line="upper"), "line"),
    (lambda r: r["strategy"]["entry_long"]["rules"][0].update(left={"value": 1}, right={"value": 2}), "al menos"),
    (lambda r: r["strategy"]["entry_long"].update(rules=[]), "condición"),
    (lambda r: r["strategy"]["entry_long"].update(rules=[r["strategy"]["entry_long"]["rules"][0]] * 17), "16"),
    (lambda r: r["strategy"].update(stop={"type": "none"}), "stop"),
    (lambda r: r["strategy"].update(stop={"type": "pct", "value": 80}), "stop.value"),
    (lambda r: r["strategy"].update(indicators=[{"id": "m", "type": "macd", "fast": 30, "slow": 26}]), "rápida"),
])
def test_validacion_estricta(mut, msg):
    r = _req(strategy=copy.deepcopy(bt.templates()[0]["strategy"]))
    mut(r)
    with pytest.raises(SpecError, match=msg):
        parse_request(r, TFS)


def test_grupos_anidados_y_or():
    s = parse_strategy({"direction": "long", "indicators": [{"id": "r", "type": "rsi"}],
                        "entry_long": {"logic": "or", "rules": [
                            {"left": {"ind": "r"}, "op": "<", "right": {"value": 20}},
                            {"logic": "and", "rules": [{"left": {"price": "close"}, "op": ">", "right": {"price": "open"}},
                                                       {"left": {"ind": "r"}, "op": "<", "right": {"value": 40}}]}]},
                        "stop": {"type": "pct", "value": 1}})
    b = bars([(10, 11, 9, 10)] * 3 + [(10, 11, 9, 9)] * 20 + [(9, 11, 8.5, 10)])
    inds = eng.compute_indicators(b, s)
    m = eng.group_mask(s.entry_long, b, inds)
    r = inds["r"]["value"]
    want = (r < 20) | ((b.c > b.o) & (r < 40))
    np.testing.assert_array_equal(m, want)
    with pytest.raises(SpecError, match="niveles"):
        deep = {"logic": "and", "rules": [{"left": {"price": "close"}, "op": ">", "right": {"value": 1}}]}
        for _ in range(3):
            deep = {"logic": "and", "rules": [deep]}
        parse_strategy({"direction": "long", "entry_long": deep, "stop": {"type": "pct", "value": 1}})


def test_vwap_solo_con_volumen_e_intradia():
    s = copy.deepcopy(bt.templates()[0]["strategy"])
    s["indicators"].append({"id": "vw", "type": "vwap"})
    s["entry_long"]["rules"].append({"left": {"price": "close"}, "op": ">", "right": {"ind": "vw"}})
    req = parse_request(_req("EURUSD", "1h", strategy=s), TFS)
    with pytest.raises(SpecError, match="volumen"):
        bt.run(rows(flat(60, 1.1), step=3600), {"symbol": "EURUSD", "cls": "forex", "decimals": 5, "hasVolume": False}, req, 3600)


def test_limite_de_tiempo_de_calculo():
    req = parse_request(_req(), TFS)
    with pytest.raises(bt.BacktestLimit):
        bt.run(_daily_rows(), SPY, req, DAY, max_seconds=-1.0)


def test_pocas_velas():
    with pytest.raises(SpecError, match="pocas velas"):
        bt.run(rows(flat(10)), SPY, parse_request(_req(), TFS), DAY)


# ════════════════════════════════════════════════════════════════════════════
# API: auth, límites, marca blanca y datos reales del motor (proveedor falso)
# ════════════════════════════════════════════════════════════════════════════
SECRET = "test-secret-backtest-0123456789"
LEAK_RE = re.compile(r"(?i)yahoo|yfinance|polygon|massive|gexbot|retraso|delay|GC=F|\^GSPC")


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _jwt(payload: dict, ttl: int = 600) -> str:
    now = int(time.time())
    payload = {**payload, "iat": now, "exp": now + ttl}
    h = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    p = _b64(json.dumps(payload).encode())
    s = _b64(hmac.new(SECRET.encode(), f"{h}.{p}".encode(), hashlib.sha256).digest())
    return f"{h}.{p}.{s}"


def _h(scope=("terminal",), sub="bt-u1"):
    return {"Authorization": f"Bearer {_jwt({'sub': sub, 'typ': 'svc', 'scope': list(scope), 'role': 'student'})}"}


class FakeProvider:
    name = "fake-bt"

    def __init__(self):
        self.data = {}
        self.fail = False

    def symbol_for(self, inst):
        return inst.provider_symbol

    def get_bars(self, symbol, interval, period):
        if self.fail:
            raise RuntimeError("Yahoo HTTP 429 https://query1.finance.yahoo.com (15 min de retraso)")
        df = self.data.get((symbol, interval))
        if df is None:
            raise RuntimeError("sin datos")
        return df.copy()

    def get_quote(self, symbols):
        return {}


@pytest.fixture
def client(monkeypatch):
    fp = FakeProvider()
    a = np.asarray(FIX["sets"]["daily"]["bars"], dtype=float)
    stamps = pd.to_datetime(a[:, 0].astype(np.int64), unit="s").tz_localize("America/New_York")
    fp.data[("GC=F", "1d")] = pd.DataFrame({"ts": stamps, "open": a[:, 1] * 4, "high": a[:, 2] * 4, "low": a[:, 3] * 4,
                                            "close": a[:, 4] * 4, "volume": a[:, 5]})
    td.register_provider("fake-bt", lambda: fp)
    monkeypatch.setenv("TERMINAL_PROVIDER", "fake-bt")
    td._provider_inst.pop("fake-bt", None)
    td.clear_cache()
    monkeypatch.setattr(aula, "JWT_SECRET", SECRET)
    monkeypatch.delenv("PROFITLAB_DEMO", raising=False)
    monkeypatch.setattr(aula, "resolve_access", lambda tok: {"authenticated": False, "has_access": False,
                                                            "user": None, "error": "aula_unreachable"})
    monkeypatch.setattr(bapi, "_limiter", bapi.hardening.RateLimiter(per_min=6000, burst=1000))
    c = TestClient(main.app)
    c.fake = fp
    yield c
    td._provider_inst.pop("fake-bt", None)
    td.clear_cache()


def test_api_auth_requerida(client):
    body = _req("XAUUSD", "1D")
    assert client.post("/api/backtest/run", json=body).status_code == 401
    assert client.get("/api/backtest/templates").status_code == 401
    assert client.post("/api/backtest/run", json=body, headers=_h(("noticias",))).status_code == 403
    bad = {"Authorization": "Bearer " + _jwt({"sub": "x", "typ": "svc", "scope": ["terminal"]})[:-3] + "abc"}
    assert client.post("/api/backtest/run", json=body, headers=bad).status_code == 401
    t = client.get("/api/backtest/templates", headers=_h())
    assert t.status_code == 200 and len(t.json()["templates"]) == 3
    assert client.get("/api/backtest/templates", headers=_h(("quant",))).status_code == 200


def test_api_backtest_con_datos_del_motor_y_marca_blanca(client):
    r = client.post("/api/backtest/run", json=_req("XAUUSD", "1D", oos={"mode": "pct", "value": 30}), headers=_h())
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["symbol"] == "XAUUSD" and j["account"]["spec"]["contract"] == 100
    d = j["data"]
    assert d["bars"] == 252 and d["warmup_bars"] == 0 and d["from"] < d["to"]
    assert j["metrics"]["trades"] == len(j["trades"]) and j["segments"]["out_of_sample"]["bars"] > 0
    assert not LEAK_RE.search(r.text)
    # Errores: genéricos y sin proveedor.
    client.fake.fail = True
    td.clear_cache()
    errs = [client.post("/api/backtest/run", json=_req("XAUUSD", "1D"), headers=_h()),
            client.post("/api/backtest/run", json=_req("ZZZZZZZ", "1D"), headers=_h()),
            client.post("/api/backtest/run", json=_req("XAUUSD", "9m"), headers=_h()),
            client.post("/api/backtest/run", content=b"{no json", headers={**_h(), "content-type": "application/json"})]
    assert [e.status_code for e in errs] == [502, 404, 422, 422]
    for e in errs:
        assert not LEAK_RE.search(e.text), e.text


def test_api_limites_cuerpo_tasa_y_concurrencia(client, monkeypatch):
    big = _req("XAUUSD", "1D", strategy={**bt.templates()[0]["strategy"], "name": "x" * 40000})
    assert client.post("/api/backtest/run", json=big, headers=_h()).status_code == 413
    monkeypatch.setattr(bapi, "_limiter", bapi.hardening.RateLimiter(per_min=60, burst=2))
    codes = [client.get("/api/backtest/templates", headers=_h(sub="bt-rl")).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    assert client.get("/api/backtest/templates", headers=_h(sub="bt-otro")).status_code == 200
    monkeypatch.setattr(bapi, "_limiter", bapi.hardening.RateLimiter(per_min=6000, burst=1000))
    import threading
    monkeypatch.setattr(bapi, "_slots", threading.BoundedSemaphore(1))
    bapi._slots.acquire()
    try:
        assert client.post("/api/backtest/run", json=_req("XAUUSD", "1D"), headers=_h()).status_code == 503
    finally:
        bapi._slots.release()
    monkeypatch.setattr(bapi, "MAX_SECONDS", -1.0)
    r = client.post("/api/backtest/run", json=_req("XAUUSD", "1D"), headers=_h())
    assert r.status_code == 422 and "tiempo" in r.json()["detail"]
