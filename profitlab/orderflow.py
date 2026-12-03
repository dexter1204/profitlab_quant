"""Order Flow ESTIMADO (Entregable 7, versión gratuita).

Fuente: velas de 1 minuto REALES del subyacente con volumen (Yahoo, gratis, sin
clave; los CFD usan su ETF: NAS100 → QQQ). Ningún proveedor gratuito da cada
operación con su lado (agresor), así que el reparto compra/venta se ESTIMA con
Bulk Volume Classification (Easley, López de Prado y O'Hara, 2012):

    z_i     = (C_i − C_{i−1}) / σ_ΔP
    compra_i = V_i · Φ(z_i)        venta_i = V_i − compra_i
    delta_i  = compra_i − venta_i  CVD = Σ delta (se reinicia en cada sesión)

σ_ΔP = desviación de los cambios de cierre de las `SIGMA_WIN` velas ANTERIORES
(sin mirar al futuro; arranca con la sesión previa). Footprint: el volumen de
compra/venta de cada vela se reparte entre las filas de precio de su rango
[mín, máx] en proporción a lo que cubre de cada fila (como el Volume Profile
«rango») y se agrupa en tramos de `bucket_min` minutos.

Imbalance (estimado): en un tramo, fila con compra ≥ ratio × venta (o al revés)
y volumen ≥ un mínimo. «Apilado»: ≥ 3 filas consecutivas del mismo lado.
Con velas de 1 min no existe el bid/ask de cada nivel: no es el imbalance
diagonal de un footprint real. TODO se declara como estimación.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

SIGMA_WIN = 60
METHOD = ("Estimación BVC (Easley, López de Prado y O'Hara, 2012) sobre velas reales de 1 min: "
          "fracción compradora = Φ(ΔP/σ). No es flujo real por operación.")
REAL_FEED_NOTE = ("El order flow real (cada operación con su lado, footprint bid/ask) necesita un feed de "
                  "operaciones y cotizaciones tick a tick; ninguna fuente gratuita lo da para EE. UU.")


def _phi(x: np.ndarray) -> np.ndarray:
    """Φ normal estándar sin scipy (erf de math, vectorizada)."""
    return 0.5 * (1.0 + np.vectorize(math.erf)(np.asarray(x, dtype=float) / math.sqrt(2.0)))


def classify(bars: pd.DataFrame, sigma_win: int = SIGMA_WIN) -> pd.DataFrame:
    """Compra/venta estimadas por vela. `bars`: ts, open, high, low, close, volume
    (ordenadas). Vela sin σ previa suficiente (< 20 cambios) → reparto 50/50 y
    `warm=False` (se declara)."""
    b = bars.sort_values("ts").reset_index(drop=True).copy()
    dp = b["close"].astype(float).diff()
    sigma = dp.shift(1).rolling(sigma_win, min_periods=20).std(ddof=1)   # solo velas anteriores
    z = (dp / sigma).where(sigma > 0)
    frac = pd.Series(_phi(z.fillna(0.0).to_numpy()), index=b.index).where(z.notna(), 0.5)
    v = pd.to_numeric(b["volume"], errors="coerce").fillna(0.0).clip(lower=0)
    b["buy"] = v * frac
    b["sell"] = v - b["buy"]
    b["delta"] = b["buy"] - b["sell"]
    b["warm"] = z.notna()
    day = pd.to_datetime(b["ts"]).dt.normalize()
    b["cvd"] = b.groupby(day)["delta"].cumsum()
    return b


def tick_for(prices: pd.Series, rows: int = 40) -> float:
    """Alto de fila «redondo» para ≈ `rows` filas en el rango del periodo."""
    lo, hi = float(prices.min()), float(prices.max())
    raw = max((hi - lo) / rows, 1e-6)
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if m * mag >= raw:
            return m * mag
    return 10 * mag


def footprint(cls: pd.DataFrame, bucket_min: int = 5, tick: float | None = None) -> dict:
    """Rejilla tramo × fila de precio con compra y venta estimadas."""
    ts = pd.to_datetime(cls["ts"])
    tick = tick or tick_for(pd.concat([cls["low"], cls["high"]]))
    lo_all = math.floor(float(cls["low"].min()) / tick) * tick
    n_rows = int(math.ceil((float(cls["high"].max()) - lo_all) / tick)) + 1
    prices = [round(lo_all + (i + 0.5) * tick, 10) for i in range(n_rows)]
    bucket = ts.dt.floor(f"{bucket_min}min")
    times = sorted(bucket.unique())
    tix = {t: i for i, t in enumerate(times)}
    buy = np.zeros((len(times), n_rows))
    sell = np.zeros((len(times), n_rows))
    for i, r in enumerate(cls.itertuples(index=False)):
        lo, hi = float(r.low), float(r.high)
        j = tix[bucket.iloc[i]]
        if hi <= lo:                                   # vela sin rango: todo a su fila
            k = min(n_rows - 1, max(0, int((r.close - lo_all) // tick)))
            buy[j, k] += r.buy
            sell[j, k] += r.sell
            continue
        k0 = max(0, int((lo - lo_all) // tick))
        k1 = min(n_rows - 1, int((hi - lo_all) // tick))
        for k in range(k0, k1 + 1):
            a = lo_all + k * tick
            w = (min(hi, a + tick) - max(lo, a)) / (hi - lo)
            if w > 0:
                buy[j, k] += r.buy * w
                sell[j, k] += r.sell * w
    return {"bucket_min": bucket_min, "tick": tick, "times": [pd.Timestamp(t) for t in times],
            "prices": prices, "buy": buy, "sell": sell}


def imbalances(fp: dict, ratio: float = 3.0, min_share: float = 0.002, stack: int = 3) -> tuple[list, list]:
    """Filas con desequilibrio estimado y tramos con ≥ `stack` filas seguidas del mismo lado."""
    buy, sell = fp["buy"], fp["sell"]
    tot = buy + sell
    min_vol = min_share * float(tot.sum())
    out, stacked = [], []
    for j, t in enumerate(fp["times"]):
        run_side, run = None, []
        for k, p in enumerate(fp["prices"]):
            side = None
            if tot[j, k] >= min_vol:
                if buy[j, k] >= ratio * max(sell[j, k], 1e-9):
                    side = "buy"
                elif sell[j, k] >= ratio * max(buy[j, k], 1e-9):
                    side = "sell"
            if side:
                r = buy[j, k] / max(sell[j, k], 1e-9) if side == "buy" else sell[j, k] / max(buy[j, k], 1e-9)
                out.append({"t": t, "price": p, "side": side, "ratio": float(min(r, 99.0)), "volume": float(tot[j, k])})
            if side and side == run_side:
                run.append(p)
            else:
                if run_side and len(run) >= stack:
                    stacked.append({"t": t, "side": run_side, "low": run[0], "high": run[-1], "rows": len(run)})
                run_side, run = side, ([p] if side else [])
        if run_side and len(run) >= stack:
            stacked.append({"t": t, "side": run_side, "low": run[0], "high": run[-1], "rows": len(run)})
    return out, stacked


def divergence(cls: pd.DataFrame, lookback: int = 30) -> str | None:
    """Precio y CVD en direcciones opuestas en las últimas `lookback` velas de la
    sesión (lectura descriptiva, no señal): 'bajista' = precio sube y CVD baja."""
    s = cls.tail(lookback)
    if len(s) < lookback:
        return None
    dp = float(s["close"].iloc[-1] - s["close"].iloc[0])
    dc = float(s["cvd"].iloc[-1] - s["cvd"].iloc[0])
    if dp > 0 and dc < 0:
        return "bajista"
    if dp < 0 and dc > 0:
        return "alcista"
    return None
