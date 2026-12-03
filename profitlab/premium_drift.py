"""Net Drift — prima de opciones negociada en el día (definición formal).

Documentado en METODOLOGIA.md §Net Drift. Resumen:

  Precio por contrato p_i (en este orden, el primero disponible y > 0):
      1. VWAP del día del contrato (Massive/Polygon `day.vwap`)  → exacto
      2. mid = (bid + ask) / 2 de la última cotización           → aproximado
      3. último precio negociado                                  → aproximado
  Prima negociada:   P_i = volumen_día_i × p_i × multiplicador_i  (USD)
  Totales:           Calls = Σ P_i (calls) · Puts = Σ P_i (puts) · Neto = Calls − Puts

  La prima es NEGOCIADA, no comprada: sin el lado agresor de cada operación no
  se puede saber si fue compra o venta. Un Neto positivo dice que se negoció
  más prima en calls que en puts, no que "entró dinero alcista".

  Curva intradía (ESTIMADA; el proveedor no da operaciones de opciones con hora):
      r_t = C_t − C_{t−1} del subyacente (r_0 = 0) · σ = desv. típica de r
      u_t = ½ + ½·tanh(r_t / (k·σ)),  k = 1.2
      w_call(t) = V_t·u_t / Σ V·u      w_put(t) = V_t·(1−u_t) / Σ V·(1−u)
      Call(t) = Calls · Σ_{s≤t} w_call(s)     Put(t) = −Puts · Σ_{s≤t} w_put(s)
  Propiedades verificadas en tests: acumulada (no decrece), termina en el total
  real, y con precio plano reparte solo por volumen.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

CURVE_K = 1.2


def contract_prices(chain: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """Precio por contrato y su origen ('vwap' | 'mid' | 'last' | 'none')."""
    n = len(chain)
    nan = pd.Series(np.nan, index=chain.index)

    def col(name):
        return pd.to_numeric(chain[name], errors="coerce") if name in chain else nan

    vwap, bid, ask, last = col("vwap"), col("bid"), col("ask"), col("last")
    mid = (bid + ask) / 2.0
    mid = mid.where((bid > 0) & (ask > 0) & (ask >= bid))
    price = pd.Series(np.nan, index=chain.index)
    src = pd.Series(["none"] * n, index=chain.index, dtype=object)
    for name, s in (("vwap", vwap), ("mid", mid), ("last", last)):
        take = price.isna() & (s > 0)
        price[take] = s[take]
        src[take] = name
    return price, src


def premium_totals(chain: pd.DataFrame) -> dict:
    vol = pd.to_numeric(chain.get("volume", 0.0), errors="coerce").fillna(0.0)
    mult = pd.to_numeric(chain["mult"], errors="coerce").fillna(100.0) if "mult" in chain else 100.0
    price, src = contract_prices(chain)
    notional = (vol * price * mult).fillna(0.0)
    is_call = chain["type"].astype(str).str.lower() == "call"
    call_tot = float(notional[is_call].sum())
    put_tot = float(notional[~is_call].sum())
    gross = call_tot + put_tot
    by_src = {k: (float(notional[src == k].sum()) / gross if gross > 0 else 0.0)
              for k in ("vwap", "mid", "last")}
    return {
        "calls": call_tot,
        "puts": put_tot,
        "net": call_tot - put_tot,
        "gross": gross,
        "contracts_traded": float(vol.sum()),
        "call_volume": float(vol[is_call].sum()),
        "put_volume": float(vol[~is_call].sum()),
        "unpriced_volume": float(vol[price.isna()].sum()),
        "price_source_share": by_src,
    }


def estimated_curve(close, volume, call_tot: float, put_tot: float, k: float = CURVE_K) -> dict:
    """Reparto estimado de los totales reales a lo largo de la sesión."""
    close = np.asarray(close, dtype=float)
    n = len(close)
    if n == 0:
        return {"call": [], "put": [], "w_call": [], "w_put": []}
    vol = np.nan_to_num(np.asarray(volume, dtype=float), nan=0.0)
    r = np.diff(close, prepend=close[0])
    sd = float(np.std(r)) or 1.0
    up = 0.5 + 0.5 * np.tanh(r / (sd * k))       # ≈1 en velas alcistas, ≈0 en bajistas
    wv = vol if vol.sum() > 0 else np.ones(n)
    cw, pw = wv * up, wv * (1.0 - up)
    cw = cw / cw.sum() if cw.sum() > 0 else np.ones(n) / n
    pw = pw / pw.sum() if pw.sum() > 0 else np.ones(n) / n
    call = call_tot * np.cumsum(cw)
    put = -put_tot * np.cumsum(pw)
    # El último punto ES el total real (evita el redondeo de la suma acumulada).
    call[-1], put[-1] = call_tot, -put_tot
    return {"call": call, "put": put, "w_call": cw, "w_put": pw}
