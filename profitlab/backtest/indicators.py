"""Backtesting · indicadores (numpy, puros y CAUSALES).

Mismas convenciones que el terminal (src/lib/terminal/indicators/*.ts), que a
su vez reproducen TA-Lib 0.8.3; las pruebas comparan contra los valores de
referencia de TA-Lib (tests/fixtures/backtest_indicators_ref.json):

  · Cada salida tiene la longitud de la entrada y lleva NaN durante el
    calentamiento: nunca se inventa un valor con menos datos de los necesarios.
  · CAUSALES: el valor en la vela t solo usa velas ≤ t. Por eso se pueden
    calcular una vez sobre toda la serie sin filtrar el futuro al motor.
  · EMA: semilla = media simple de las n primeras; α = 2/(n+1).
  · RSI y ATR: suavizado de Wilder con semilla = media simple (TA-Lib).
  · MACD: línea = EMA(rápida) − EMA(lenta) (cada una con su semilla); la señal
    es una EMA de la línea desde su primer valor. Coincide con TA-Lib una vez
    convergida (el terminal lo compara desde la vela 120).
  · Bollinger: desviación típica POBLACIONAL (ddof = 0), como TA-Lib.
  · Donchian: máximo de los máximos / mínimo de los mínimos de n velas,
    INCLUIDA la actual (TA-Lib MAX/MIN). Para una ruptura se compara con la
    vela anterior (desplazamiento 1 en la regla).
  · VWAP: anclado a la sesión (día de la hora de pared, floor(t/86400)), precio
    hlc3 por defecto, acumulado con base para estabilidad numérica (igual que
    anchoredVwap del terminal). Sin volumen en la sesión → NaN.
"""

from __future__ import annotations

import numpy as np

NAN = np.nan


def _nan(n: int) -> np.ndarray:
    return np.full(n, NAN, dtype=float)


def source(o: np.ndarray, h: np.ndarray, lo: np.ndarray, c: np.ndarray, src: str) -> np.ndarray:
    """Precio de entrada del indicador (mismas claves que Source de types.ts)."""
    if src == "open":
        return o
    if src == "high":
        return h
    if src == "low":
        return lo
    if src == "hl2":
        return (h + lo) / 2.0
    if src == "hlc3":
        return (h + lo + c) / 3.0
    if src == "ohlc4":
        return (o + h + lo + c) / 4.0
    return c


def sma(x: np.ndarray, n: int) -> np.ndarray:
    """Media simple de n valores (suma exacta por ventana)."""
    out = _nan(len(x))
    if n < 1 or len(x) < n:
        return out
    out[n - 1:] = np.convolve(x, np.ones(n), mode="valid") / n
    return out


def ema(x: np.ndarray, n: int) -> np.ndarray:
    """EMA con semilla = SMA de los n primeros valores (TA-Lib)."""
    out = _nan(len(x))
    if n < 1 or len(x) < n:
        return out
    a = 2.0 / (n + 1)
    prev = float(np.sum(x[:n])) / n
    out[n - 1] = prev
    for i in range(n, len(x)):
        prev = a * x[i] + (1 - a) * prev
        out[i] = prev
    return out


def _from_first(x: np.ndarray, fn) -> np.ndarray:
    """Aplica `fn` desde el primer valor definido (series con NaN iniciales)."""
    out = _nan(len(x))
    ok = np.flatnonzero(~np.isnan(x))
    if not len(ok):
        return out
    f = int(ok[0])
    out[f:] = fn(x[f:])
    return out


def rsi(x: np.ndarray, n: int) -> np.ndarray:
    """RSI de Wilder (TA-Lib): primer valor en la vela n."""
    out = _nan(len(x))
    if n < 1 or len(x) <= n:
        return out
    d = np.diff(x)
    gain = float(np.sum(np.where(d[:n] > 0, d[:n], 0.0))) / n
    loss = float(np.sum(np.where(d[:n] < 0, -d[:n], 0.0))) / n

    def val() -> float:
        return 0.0 if gain + loss == 0 else 100.0 * gain / (gain + loss)

    out[n] = val()
    for i in range(n + 1, len(x)):
        di = x[i] - x[i - 1]
        gain = (gain * (n - 1) + (di if di > 0 else 0.0)) / n
        loss = (loss * (n - 1) + (-di if di < 0 else 0.0)) / n
        out[i] = val()
    return out


def true_range(h: np.ndarray, lo: np.ndarray, c: np.ndarray) -> np.ndarray:
    out = _nan(len(h))
    if len(h) > 1:
        pc = c[:-1]
        out[1:] = np.maximum.reduce([h[1:] - lo[1:], np.abs(h[1:] - pc), np.abs(lo[1:] - pc)])
    return out


def atr(h: np.ndarray, lo: np.ndarray, c: np.ndarray, n: int) -> np.ndarray:
    """ATR de Wilder (TA-Lib): semilla = media de TR[1..n], primer valor en la vela n."""
    out = _nan(len(h))
    if n < 1 or len(h) <= n:
        return out
    tr = true_range(h, lo, c)
    prev = float(np.sum(tr[1:n + 1])) / n
    out[n] = prev
    for i in range(n + 1, len(h)):
        prev = (prev * (n - 1) + tr[i]) / n
        out[i] = prev
    return out


def macd(x: np.ndarray, fast: int, slow: int, signal: int) -> dict[str, np.ndarray]:
    line = ema(x, fast) - ema(x, slow)          # NaN donde alguna no está definida
    sig = _from_first(line, lambda v: ema(v, signal))
    return {"macd": line, "signal": sig, "hist": line - sig}


def _rolling(x: np.ndarray, n: int, fn) -> np.ndarray:
    out = _nan(len(x))
    if n < 1 or len(x) < n:
        return out
    out[n - 1:] = fn(np.lib.stride_tricks.sliding_window_view(x, n), axis=1)
    return out


def bollinger(x: np.ndarray, n: int, mult: float) -> dict[str, np.ndarray]:
    mid = sma(x, n)
    sd = _rolling(x, n, np.std)                 # ddof = 0 (poblacional)
    return {"upper": mid + mult * sd, "middle": mid, "lower": mid - mult * sd}


def donchian(h: np.ndarray, lo: np.ndarray, n: int) -> dict[str, np.ndarray]:
    up = _rolling(h, n, np.max)
    dn = _rolling(lo, n, np.min)
    return {"upper": up, "middle": (up + dn) / 2.0, "lower": dn}


def vwap(t: np.ndarray, price: np.ndarray, vol: np.ndarray) -> np.ndarray:
    """VWAP de sesión (día de pared). Igual que anchoredVwap del terminal."""
    out = _nan(len(t))
    cur, base, s1, v = None, 0.0, 0.0, 0.0
    for i in range(len(t)):
        k = int(t[i]) // 86400
        if k != cur:
            cur, base, s1, v = k, float(price[i]), 0.0, 0.0
        vi = float(vol[i]) if np.isfinite(vol[i]) else 0.0
        s1 += (price[i] - base) * vi
        v += vi
        if v > 0:
            out[i] = base + s1 / v
    return out
