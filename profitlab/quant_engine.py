"""Quant Analytics Engine (Entregable 8): estadística, regímenes y rendimiento.

Módulo puro y reutilizable (numpy/pandas, sin scipy: sus DLL las bloquea Smart
App Control en algunos Windows). Entrada: cierres diarios REALES; nada se
simula. Validado contra scipy 1.18 / statsmodels 0.15 sobre cierres reales
congelados (tests/fixtures/quant_engine_ref.json).

Convenciones (METODOLOGIA.md §Quant Analytics Engine):
  · rendimientos logarítmicos para estadística; simples para rendimiento/beta;
  · 252 sesiones por año; volatilidad anualizada = desv(ddof=1)·√252;
  · asimetría y curtosis con el estimador sesgado (momentos muestrales, como
    scipy.stats por defecto); curtosis en exceso;
  · VaR/CVaR históricos (pérdida positiva), cuantil con interpolación lineal;
  · los regímenes en t solo usan datos ≤ t (sin mirar al futuro).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

TRADING_DAYS = 252


# ── distribución χ² sin scipy ────────────────────────────────────────────────
def _gammq(a: float, x: float) -> float:
    """Función gamma incompleta regularizada superior Q(a, x) (Numerical Recipes:
    serie para x < a+1, fracción continua de Lentz en otro caso)."""
    if x <= 0:
        return 1.0
    gln = math.lgamma(a)
    if x < a + 1.0:
        ap, s, d = a, 1.0 / a, 1.0 / a
        for _ in range(1000):
            ap += 1.0
            d *= x / ap
            s += d
            if abs(d) < abs(s) * 1e-15:
                break
        return max(0.0, 1.0 - s * math.exp(-x + a * math.log(x) - gln))
    b = x + 1.0 - a
    c = 1.0 / 1e-300
    d = 1.0 / b
    h = d
    for i in range(1, 1000):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        d = 1e-300 if abs(d) < 1e-300 else d
        c = b + an / c
        c = 1e-300 if abs(c) < 1e-300 else c
        d = 1.0 / d
        de = d * c
        h *= de
        if abs(de - 1.0) < 1e-15:
            break
    return math.exp(-x + a * math.log(x) - gln) * h


def chi2_sf(x: float, k: int) -> float:
    """P(χ²_k > x)."""
    return _gammq(k / 2.0, x / 2.0)


# ── rendimientos ─────────────────────────────────────────────────────────────
def _clean(close: pd.Series) -> pd.Series:
    s = pd.Series(close, dtype=float).dropna()
    s = s[s > 0]
    s = s[~s.index.duplicated(keep="last")].sort_index()
    return s


def log_returns(close: pd.Series) -> pd.Series:
    s = _clean(close)
    return np.log(s).diff().dropna()


def simple_returns(close: pd.Series) -> pd.Series:
    s = _clean(close)
    return s.pct_change().dropna()


def _q(x: np.ndarray, p: float) -> float:
    return float(np.quantile(x, p, method="linear"))


def describe(close: pd.Series, lags: int = 10) -> dict:
    """Estadística de los rendimientos logarítmicos diarios."""
    r = log_returns(close).to_numpy()
    n = len(r)
    if n < max(30, lags + 5):
        raise ValueError(f"Datos insuficientes: {n} rendimientos (mínimo {max(30, lags + 5)}).")
    m = r.mean()
    dev = r - m
    m2, m3, m4 = (dev ** 2).mean(), (dev ** 3).mean(), (dev ** 4).mean()
    skew = m3 / m2 ** 1.5
    kurt = m4 / m2 ** 2 - 3.0
    jb = n / 6.0 * (skew ** 2 + kurt ** 2 / 4.0)
    denom = (dev ** 2).sum()
    acf = [float((dev[k:] * dev[:-k]).sum() / denom) for k in range(1, lags + 1)]
    lb = n * (n + 2) * sum(a * a / (n - k) for k, a in enumerate(acf, start=1))
    losses = -r
    var95, var99 = _q(losses, 0.95), _q(losses, 0.99)
    return {
        "n": n,
        "mean_daily": float(m), "mean_ann": float(m * TRADING_DAYS),
        "vol_daily": float(r.std(ddof=1)), "vol_ann": float(r.std(ddof=1) * math.sqrt(TRADING_DAYS)),
        "skew": float(skew), "kurt_excess": float(kurt),
        "jarque_bera": float(jb), "jarque_bera_p": float(chi2_sf(jb, 2)),
        "acf": acf, "ljung_box": float(lb), "ljung_box_lags": lags, "ljung_box_p": float(chi2_sf(lb, lags)),
        "var95": var95, "var99": var99,
        "cvar95": float(losses[losses >= var95].mean()), "cvar99": float(losses[losses >= var99].mean()),
        "min": float(r.min()), "max": float(r.max()),
    }


# ── drawdown y rendimiento ───────────────────────────────────────────────────
def drawdown(close: pd.Series) -> dict:
    s = _clean(close)
    peak = s.cummax()
    dd = s / peak - 1.0
    trough = dd.idxmin()
    peak_at = s.loc[:trough].idxmax()
    after = s.loc[trough:]
    rec = after[after >= s.loc[peak_at]]
    recovery = rec.index[0] if len(rec) else None
    end = recovery if recovery is not None else s.index[-1]
    return {
        "series": dd, "max_dd": float(dd.min()),
        "peak": peak_at, "trough": trough, "recovery": recovery,
        "duration_days": int((pd.Timestamp(end) - pd.Timestamp(peak_at)).days),
        "current_dd": float(dd.iloc[-1]),
    }


def performance(close: pd.Series, rf: float = 0.0) -> dict:
    """Rendimiento de mantener el activo (buy & hold) en el periodo. `rf` anual."""
    s = _clean(close)
    r = s.pct_change().dropna().to_numpy()
    if len(r) < 30:
        raise ValueError("Datos insuficientes para medir el rendimiento (mínimo 30 sesiones).")
    years = (s.index[-1] - s.index[0]).days / 365.25
    total = s.iloc[-1] / s.iloc[0] - 1.0
    cagr = (1.0 + total) ** (1.0 / years) - 1.0 if years > 0 else float("nan")
    ex = r - rf / TRADING_DAYS
    vol = r.std(ddof=1) * math.sqrt(TRADING_DAYS)
    sharpe = ex.mean() / ex.std(ddof=1) * math.sqrt(TRADING_DAYS) if ex.std(ddof=1) > 0 else float("nan")
    down = np.sqrt(np.mean(np.minimum(ex, 0.0) ** 2))
    sortino = ex.mean() / down * math.sqrt(TRADING_DAYS) if down > 0 else float("nan")
    dd = drawdown(s)
    wins, losses = r[r > 0], r[r < 0]
    return {
        "start": s.index[0], "end": s.index[-1], "years": float(years),
        "total_return": float(total), "cagr": float(cagr), "vol_ann": float(vol),
        "sharpe": float(sharpe), "sortino": float(sortino),
        "calmar": float(cagr / abs(dd["max_dd"])) if dd["max_dd"] < 0 else float("nan"),
        "max_dd": dd["max_dd"], "dd_duration_days": dd["duration_days"], "current_dd": dd["current_dd"],
        "hit_rate": float((r > 0).mean()),
        "avg_win": float(wins.mean()) if len(wins) else float("nan"),
        "avg_loss": float(losses.mean()) if len(losses) else float("nan"),
        "best_day": float(r.max()), "worst_day": float(r.min()),
        "rf": rf,
    }


# ── series móviles y beta ────────────────────────────────────────────────────
def rolling(close: pd.Series, bench: pd.Series | None = None,
            vol_win: int = 20, sharpe_win: int = 63, beta_win: int = 63) -> pd.DataFrame:
    s = _clean(close)
    r = s.pct_change()
    out = pd.DataFrame(index=s.index)
    out["vol"] = np.log(s).diff().rolling(vol_win).std(ddof=1) * math.sqrt(TRADING_DAYS)
    mu = r.rolling(sharpe_win).mean()
    sd = r.rolling(sharpe_win).std(ddof=1)
    out["sharpe"] = mu / sd * math.sqrt(TRADING_DAYS)
    if bench is not None:
        b = _clean(bench).reindex(s.index).ffill(limit=3).pct_change()
        cov = r.rolling(beta_win).cov(b)
        out["beta"] = cov / b.rolling(beta_win).var()
        out["corr"] = r.rolling(beta_win).corr(b)
    return out


# ── regímenes ────────────────────────────────────────────────────────────────
VOL_REGIMES = ("baja", "normal", "alta")
TREND_REGIMES = ("alcista", "lateral", "bajista")


def regimes(close: pd.Series, vol_win: int = 20, lookback: int = 252,
            sma_long: int = 200, sma_short: int = 50, slope_win: int = 20) -> pd.DataFrame:
    """Régimen diario sin mirar al futuro.
    · Volatilidad: percentil de la HV20 de hoy dentro de las `lookback` HV20
      anteriores (incluida hoy): < 1/3 baja, > 2/3 alta, si no normal.
    · Tendencia: cierre > SMA200 y SMA50 subiendo (vs hace 20 sesiones) →
      alcista; cierre < SMA200 y SMA50 bajando → bajista; si no lateral."""
    s = _clean(close)
    hv = np.log(s).diff().rolling(vol_win).std(ddof=1) * math.sqrt(TRADING_DAYS)
    pct = hv.rolling(lookback, min_periods=lookback).apply(lambda w: (w <= w[-1]).mean(), raw=True)
    vol = pd.Series(np.where(pct.isna(), None, np.where(pct < 1 / 3, "baja", np.where(pct > 2 / 3, "alta", "normal"))),
                    index=s.index, dtype=object)
    sl, ss = s.rolling(sma_long).mean(), s.rolling(sma_short).mean()
    slope = ss - ss.shift(slope_win)
    ok = sl.notna() & slope.notna()
    trend = np.where(~ok, None, np.where((s > sl) & (slope > 0), "alcista",
                                         np.where((s < sl) & (slope < 0), "bajista", "lateral")))
    return pd.DataFrame({"close": s, "hv20": hv, "hv_pct": pct, "vol": vol,
                         "sma200": sl, "sma50": ss, "trend": pd.Series(trend, index=s.index, dtype=object)})


def conditional_forward(reg: pd.DataFrame, horizons=(5, 20)) -> list[dict]:
    """Rendimiento FUTURO (simple, h sesiones) condicionado al régimen de hoy.
    Las ventanas se solapan: `n_indep` ≈ n/h es el número de observaciones
    independientes (lo que de verdad pesa estadísticamente)."""
    s = reg["close"]
    out = []
    for kind, labels in (("vol", VOL_REGIMES), ("trend", TREND_REGIMES)):
        for h in horizons:
            fwd = s.shift(-h) / s - 1.0
            for lab in labels:
                x = fwd[(reg[kind] == lab) & fwd.notna()].to_numpy()
                n = len(x)
                out.append({
                    "kind": kind, "regime": lab, "horizon": h, "n": n, "n_indep": n // h,
                    "mean": float(x.mean()) if n else None,
                    "median": float(np.median(x)) if n else None,
                    "std": float(x.std(ddof=1)) if n > 1 else None,
                    "hit_rate": float((x > 0).mean()) if n else None,
                })
    return out


def regime_share(reg: pd.DataFrame) -> dict:
    """Fracción de días en cada régimen (solo días con régimen definido)."""
    out = {}
    for kind, labels in (("vol", VOL_REGIMES), ("trend", TREND_REGIMES)):
        v = reg[kind].dropna()
        out[kind] = {lab: float((v == lab).mean()) if len(v) else None for lab in labels}
    return out


# ── estacionalidad e histograma ──────────────────────────────────────────────
WEEKDAYS = ("lun", "mar", "mié", "jue", "vie")
MONTHS = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


def seasonality(close: pd.Series) -> dict:
    s = _clean(close)
    r = s.pct_change().dropna()
    wd = r.groupby(r.index.dayofweek)
    m = s.resample("ME").last().pct_change().dropna()
    mo = m.groupby(m.index.month)
    return {
        "weekday": [{"label": WEEKDAYS[i], "mean": float(wd.mean().get(i, np.nan)),
                     "hit_rate": float((r[r.index.dayofweek == i] > 0).mean()) if i in wd.groups else None,
                     "n": int(wd.size().get(i, 0))} for i in range(5)],
        "month": [{"label": MONTHS[i - 1], "mean": float(mo.mean().get(i, np.nan)),
                   "hit_rate": float((m[m.index.month == i] > 0).mean()) if i in mo.groups else None,
                   "n": int(mo.size().get(i, 0))} for i in range(1, 13)],
    }


def histogram(close: pd.Series, bins: int = 50) -> dict:
    """Histograma de rendimientos log diarios + la normal con la misma media y desviación."""
    r = log_returns(close).to_numpy()
    counts, edges = np.histogram(r, bins=bins)
    centers = (edges[:-1] + edges[1:]) / 2
    w = edges[1] - edges[0]
    mu, sd = r.mean(), r.std(ddof=1)
    normal = len(r) * w * np.exp(-0.5 * ((centers - mu) / sd) ** 2) / (sd * math.sqrt(2 * math.pi))
    return {"centers": centers.tolist(), "counts": counts.astype(int).tolist(), "normal": normal.tolist(), "width": float(w)}
