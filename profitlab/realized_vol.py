"""Volatilidad realizada (intradía e histórica) — Volatility Drift.

Definiciones (documentadas en METODOLOGIA.md §Volatility Drift):

  r_t      = ln(C_t / C_{t-1}) DENTRO de la sesión regular. El primer retorno
             de cada sesión (el hueco de la noche) se descarta: no es
             volatilidad intradía.
  RV_w(t)  = desv. típica muestral (ddof=1) de los últimos w retornos
             × √(252 × barras_por_sesión) × 100            [% anual]
             La ventana puede empezar en la sesión anterior: así hay valor
             desde la primera vela del día (antes hacían falta w+2 velas de hoy).
  HV_n     = desv. típica de ln(C_d / C_{d-1}) diarios de las últimas n sesiones
             × √252 × 100                                    [% anual]
  Parkinson_n = √( Σ ln(H_d/L_d)² / (4·ln2·n) ) × √252 × 100
  z intradía = (RV_hoy(09:30→ahora) − media) / desv, comparando con la RV de las
             sesiones anteriores en la MISMA franja horaria (la volatilidad de la
             apertura es mayor que la del resto del día).
  Estado:    z ≥ +1 → expansión · z ≤ −1 → contracción · si no, normal.
  Estructura: HV10 / HV60 ≥ 1.25 → expansión · ≤ 0.80 → contracción.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

TRADING_DAYS = 252
SESSION_MIN = 390
Z_MIN_SAMPLE = 5


def bars_per_session(interval_min: float) -> float:
    return SESSION_MIN / float(interval_min)


def intraday_returns(ts, close) -> np.ndarray:
    """Log-retornos dentro de cada sesión; el primero de cada fecha es NaN."""
    ts = pd.to_datetime(pd.Series(ts)).reset_index(drop=True)
    c = pd.Series(np.asarray(close, dtype=float))
    r = np.log(c / c.shift(1))
    new_day = ts.dt.normalize() != ts.dt.normalize().shift(1)
    r[new_day.to_numpy()] = np.nan
    r[~np.isfinite(r)] = np.nan
    return r.to_numpy()


def rolling_rv(rets, window: int, interval_min: float = 1.0, min_periods: int | None = None) -> np.ndarray:
    """RV anualizada (%) sobre los últimos `window` retornos válidos (los NaN
    del hueco nocturno no cuentan como retorno)."""
    r = pd.Series(np.asarray(rets, dtype=float))
    ann = math.sqrt(TRADING_DAYS * bars_per_session(interval_min))
    valid = r.dropna()
    mp = window if min_periods is None else min_periods
    rv = valid.rolling(window, min_periods=mp).std(ddof=1) * ann * 100.0
    # En la vela del hueco nocturno no hay retorno nuevo: la lectura es la de la
    # ventana que termina en el cierre anterior.
    return rv.reindex(r.index).ffill().to_numpy()


def session_rv_upto(ts, close, minute_of_day: int, interval_min: float) -> dict:
    """RV de cada sesión desde la apertura hasta `minute_of_day` (minutos desde
    medianoche, hora NY, inclusive). Devuelve {fecha: (rv %, n_retornos)}."""
    ts = pd.to_datetime(pd.Series(ts)).reset_index(drop=True)
    r = pd.Series(intraday_returns(ts, close))
    mins = ts.dt.hour * 60 + ts.dt.minute
    ann = math.sqrt(TRADING_DAYS * bars_per_session(interval_min))
    out = {}
    for d, idx in r.groupby(ts.dt.normalize()).groups.items():
        sel = r.loc[idx][mins.loc[idx] <= minute_of_day].dropna()
        if len(sel) >= 2:
            out[pd.Timestamp(d).date()] = (float(sel.std(ddof=1) * ann * 100.0), int(len(sel)))
    return out


def zscore(x: float | None, sample) -> dict | None:
    s = np.asarray([v for v in sample if v is not None and math.isfinite(v)], dtype=float)
    if x is None or not math.isfinite(x) or len(s) < Z_MIN_SAMPLE:
        return None
    sd = float(s.std(ddof=1))
    if sd <= 0:
        return None
    mean = float(s.mean())
    return {"value": (x - mean) / sd, "x": float(x), "mean": mean, "std": sd, "n": int(len(s)),
            "pct_rank": float((s < x).mean() * 100.0)}


def state_from_z(z: float | None) -> str | None:
    if z is None or not math.isfinite(z):
        return None
    return "expansion" if z >= 1.0 else "contraction" if z <= -1.0 else "normal"


def state_from_ratio(ratio: float | None) -> str | None:
    if ratio is None or not math.isfinite(ratio) or ratio <= 0:
        return None
    return "expansion" if ratio >= 1.25 else "contraction" if ratio <= 0.80 else "normal"


def hv_series(close, window: int) -> pd.Series:
    c = pd.Series(np.asarray(close, dtype=float))
    r = np.log(c / c.shift(1))
    return r.rolling(window).std(ddof=1) * math.sqrt(TRADING_DAYS) * 100.0


def parkinson(high, low, window: int) -> float | None:
    h = np.asarray(high, dtype=float)[-window:]
    l_ = np.asarray(low, dtype=float)[-window:]
    ok = np.isfinite(h) & np.isfinite(l_) & (h > 0) & (l_ > 0)
    if ok.sum() < max(2, window // 2):
        return None
    x = np.log(h[ok] / l_[ok]) ** 2
    return float(math.sqrt(x.sum() / (4.0 * math.log(2.0) * ok.sum())) * math.sqrt(TRADING_DAYS) * 100.0)
