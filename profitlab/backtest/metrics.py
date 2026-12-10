"""Backtesting · métricas de un tramo (operaciones + curva de equity).

Definiciones (todas en USD, la moneda de la cuenta):
  · Beneficio neto = equity final − capital inicial; rentabilidad = neto / capital.
  · Drawdown máximo sobre la curva de equity MARCADA A MERCADO al cierre de
    cada vela (valor de liquidación), con el capital inicial como primer pico:
    absoluto (USD) y % del pico.
  · Profit factor = Σ ganancias / |Σ pérdidas| (null si no hay pérdidas: infinito).
  · Win rate = operaciones con P&L > 0 / total (una de P&L 0 no es ganadora).
  · Expectativa = P&L medio por operación (USD) y R medio (solo operaciones con
    stop, que tienen riesgo inicial definido).
  · Sharpe: retornos DIARIOS de la curva de equity (último valor de cada día de
    la hora de pared), tasa libre de riesgo 0, anualizado × √252 (× √365 en
    cripto, que cotiza todos los días). No se da con menos de 30 retornos
    diarios ni en temporalidades semanal/mensual (no hay equity diaria).
  · Rachas: máximo de ganadoras y de perdedoras seguidas.
  · Distribución de R: histograma con cubos de 0,5 R (los extremos se agrupan
    en ≤ −5 R y ≥ +10 R).
"""

from __future__ import annotations

import math
from typing import Optional

import numpy as np

MIN_SHARPE_DAYS = 30
R_BIN = 0.5
R_MIN, R_MAX = -5.0, 10.0


def _f(x) -> Optional[float]:
    if x is None:
        return None
    x = float(x)
    return x if math.isfinite(x) else None


def drawdown(equity: np.ndarray, capital: float) -> tuple[float, float]:
    """(máximo absoluto, máximo en % del pico)."""
    if not len(equity):
        return 0.0, 0.0
    curve = np.concatenate([[capital], equity])
    peak = np.maximum.accumulate(curve)
    dd = peak - curve
    with np.errstate(divide="ignore", invalid="ignore"):
        pct = np.where(peak > 0, dd / peak, 0.0)
    return float(dd.max()), float(pct.max() * 100.0)


def streaks(pnls: list[float]) -> tuple[int, int]:
    best_w = best_l = cur_w = cur_l = 0
    for p in pnls:
        if p > 0:
            cur_w, cur_l = cur_w + 1, 0
        elif p < 0:
            cur_w, cur_l = 0, cur_l + 1
        else:                                    # P&L 0: corta las dos rachas
            cur_w = cur_l = 0
        best_w, best_l = max(best_w, cur_w), max(best_l, cur_l)
    return best_w, best_l


def sharpe(times: np.ndarray, equity: np.ndarray, capital: float, ann_days: int, daily_ok: bool) -> tuple[Optional[float], Optional[str], int]:
    """(Sharpe anualizado, motivo si no se da, nº de retornos diarios)."""
    if not daily_ok:
        return None, "Temporalidad superior a diaria: no hay equity diaria para el Sharpe.", 0
    if not len(equity):
        return None, "Sin datos.", 0
    days = np.asarray(times, dtype=np.int64) // 86400
    last = np.r_[days[1:] != days[:-1], True]
    daily = np.concatenate([[capital], equity[last]])
    with np.errstate(divide="ignore", invalid="ignore"):
        rets = np.diff(daily) / daily[:-1]
    rets = rets[np.isfinite(rets)]
    n = len(rets)
    if n < MIN_SHARPE_DAYS:
        return None, f"Pocos datos: {n} retornos diarios (mínimo {MIN_SHARPE_DAYS}).", n
    sd = float(np.std(rets, ddof=1))
    if sd == 0:
        return None, "Equity sin variación.", n
    return float(np.mean(rets) / sd * math.sqrt(ann_days)), None, n


def r_histogram(rs: list[float]) -> list[dict]:
    if not rs:
        return []
    lo = max(R_MIN, math.floor(min(rs) / R_BIN) * R_BIN)
    hi = min(R_MAX, math.ceil(max(rs) / R_BIN) * R_BIN)
    if hi <= lo:
        hi = lo + R_BIN
    n = int(round((hi - lo) / R_BIN))
    counts = [0] * n
    for r in rs:
        k = int(math.floor((min(max(r, lo), hi - 1e-12) - lo) / R_BIN))
        counts[min(max(k, 0), n - 1)] += 1
    return [{"from": round(lo + k * R_BIN, 4), "to": round(lo + (k + 1) * R_BIN, 4), "count": counts[k],
             "open_low": k == 0 and lo == R_MIN, "open_high": k == n - 1 and hi == R_MAX} for k in range(n)]


def summarize(trades: list[dict], equity: np.ndarray, times: np.ndarray, capital: float,
              ann_days: int, daily_ok: bool, bars_in_pos: int = 0) -> dict:
    pnls = [float(t["pnl"]) for t in trades]
    rs = [float(t["r"]) for t in trades if t.get("r") is not None]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    final = float(equity[-1]) if len(equity) else capital
    gw, gl = sum(wins), -sum(losses)
    dd_abs, dd_pct = drawdown(equity, capital)
    sh, sh_note, sh_n = sharpe(times, equity, capital, ann_days, daily_ok)
    w_streak, l_streak = streaks(pnls)
    n = len(trades)
    return {
        "trades": n,
        "net_profit": final - capital,
        "return_pct": (final - capital) / capital * 100.0,
        "final_equity": final,
        "max_drawdown": dd_abs,
        "max_drawdown_pct": dd_pct,
        "profit_factor": (gw / gl) if gl > 0 else None,
        "profit_factor_inf": gl == 0 and gw > 0,
        "gross_profit": gw,
        "gross_loss": gl,
        "win_rate": (len(wins) / n * 100.0) if n else None,
        "wins": len(wins),
        "losses": len(losses),
        "avg_win": (gw / len(wins)) if wins else None,
        "avg_loss": (-gl / len(losses)) if losses else None,
        "expectancy": (sum(pnls) / n) if n else None,
        "expectancy_r": (sum(rs) / len(rs)) if rs else None,
        "trades_with_r": len(rs),
        "sharpe": _f(sh),
        "sharpe_note": sh_note,
        "sharpe_days": sh_n,
        "sharpe_assumption": f"Retornos diarios de la equity, tasa libre de riesgo 0, anualizado ×√{ann_days}.",
        "max_win_streak": w_streak,
        "max_loss_streak": l_streak,
        "avg_bars": (sum(t["bars"] for t in trades) / n) if n else None,
        "exposure_pct": (bars_in_pos / len(equity) * 100.0) if len(equity) else 0.0,
        "commission": sum(float(t["commission"]) for t in trades),
        "r_histogram": r_histogram(rs),
    }
