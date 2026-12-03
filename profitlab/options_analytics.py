"""Options Analytics (Entregable 6): griegas de la cadena, smile/skew y estructura temporal.

Todo se calcula con la cadena REAL del proveedor; aquí no se inventa ningún dato.
Fórmulas y unidades documentadas en METODOLOGIA.md §Options Analytics.

Griegas por contrato: Black-Scholes-Merton (profitlab.greeks, verificado contra
QuantLib en tests/test_entregable6.py) con la IV de cada contrato y el T de
profitlab.timeutil (cierre 16:00 NY, días naturales / 365).

Exposiciones (USD) = griega × OI × multiplicador × escala, con signo según la
convención (la misma que el DEX del Entregable 2):
  · "oi_net": la griega del open interest con su propio signo (la posición
    larga de los tenedores). No supone quién es el dealer.
  · "dealer": SUPUESTO de dealers largos en calls y cortos en puts (coherente
    con el GEX). Estimación, no posición observada.

Smile: por vencimiento, solo contratos fuera del dinero respecto al forward
(puts con K < F, calls con K ≥ F) y solo con IV REAL (del proveedor o
calculada desde su precio). Los contratos con IV imputada por la mediana del
vencimiento se excluyen: dibujarían un smile plano que no existe.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from . import greeks
from . import timeutil
from .exposures import DEX_CONVENTIONS, DEFAULT_DEX_CONVENTION, ChainContext, _mult

GREEKS = ("delta", "gamma", "theta", "vega", "rho", "vanna", "charm")

# Unidad de cada exposición (lo que significa 1 unidad en el gráfico).
UNITS = {
    "delta": "USD equivalentes en subyacente (Δ·OI·mult·S)",
    "gamma": "USD de delta por 1 % de movimiento del subyacente (Γ·OI·mult·S²·1 %)",
    "theta": "USD por día natural (Θ/365·OI·mult)",
    "vega": "USD por 1 punto de volatilidad (ν/100·OI·mult)",
    "rho": "USD por 1 punto porcentual de tipo de interés (ρ/100·OI·mult)",
    "vanna": "USD de delta por 1 punto de volatilidad (∂Δ/∂σ/100·OI·mult·S)",
    "charm": "USD de delta por día natural (∂Δ/∂t/365·OI·mult·S)",
}

GREEK_CONVENTIONS = {
    "oi_net": "Griega del open interest con su propio signo (posición larga de los "
              "tenedores). No supone quién es el dealer.",
    "dealer": DEX_CONVENTIONS["dealer"],
}

# IV admitida en el smile (las demás fuentes son imputadas o inexistentes).
REAL_IV_SOURCES = ("vendor", "quotes")


def _conv(value: str | None) -> str:
    v = (value or DEFAULT_DEX_CONVENTION).strip().lower()
    return v if v in GREEK_CONVENTIONS else DEFAULT_DEX_CONVENTION


# ── griegas por contrato ─────────────────────────────────────────────────────
def contract_greeks(chain: pd.DataFrame, ctx: ChainContext) -> pd.DataFrame:
    """Griegas por acción de cada contrato (unidades BSM: por año / por 1.0 de σ o r)."""
    t = timeutil.year_fraction(chain["expiry"], ctx.asof)
    K = chain["strike"].to_numpy(float)
    iv = chain["iv"].to_numpy(float)
    is_call = chain["type"].str.lower().to_numpy() == "call"
    S, r, q = ctx.spot, ctx.r, ctx.q

    def both(fn):
        c = fn(S, K, t, r, iv, q, "call")
        p = fn(S, K, t, r, iv, q, "put")
        return np.where(is_call, c, p)

    return pd.DataFrame({
        "t": t,
        "delta": both(greeks.delta),
        "gamma": greeks.gamma(S, K, t, r, iv, q),
        "theta": both(greeks.theta),
        "vega": greeks.vega(S, K, t, r, iv, q),
        "rho": both(greeks.rho),
        "vanna": greeks.vanna(S, K, t, r, iv, q),
        "charm": both(greeks.charm),
    }, index=chain.index)


def contract_exposures(chain: pd.DataFrame, ctx: ChainContext,
                       convention: str | None = None) -> pd.DataFrame:
    """Exposición en USD de cada contrato (× OI × mult) en las unidades de UNITS."""
    g = contract_greeks(chain, ctx)
    S = ctx.spot
    is_call = chain["type"].str.lower().to_numpy() == "call"
    sign = np.where(is_call, 1.0, -1.0) if _conv(convention) == "dealer" else 1.0
    w = sign * chain["oi"].to_numpy(float) * _mult(chain)
    out = pd.DataFrame({
        "strike": chain["strike"].to_numpy(float),
        "expiry": pd.to_datetime(chain["expiry"]).to_numpy(),
        "type": np.where(is_call, "call", "put"),
        "delta": w * g["delta"].to_numpy() * S,
        "gamma": w * g["gamma"].to_numpy() * S * S * 0.01,
        "theta": w * g["theta"].to_numpy() / 365.0,
        "vega": w * g["vega"].to_numpy() / 100.0,
        "rho": w * g["rho"].to_numpy() / 100.0,
        "vanna": w * g["vanna"].to_numpy() * S / 100.0,
        "charm": w * g["charm"].to_numpy() * S / 365.0,
    })
    return out


def greek_grid(chain: pd.DataFrame, ctx: ChainContext, convention: str | None = None,
               lo: float | None = None, hi: float | None = None,
               bucket: float | None = None) -> dict:
    """Matrices [strike][vencimiento] por griega y lado (call/put) en strikes
    [lo, hi]. `bucket` agrupa strikes en tramos SUMANDO (no suaviza). Celda sin
    contratos = None (hueco, no cero). Los totales son de toda la cadena."""
    full = contract_exposures(chain, ctx, convention)
    ex = full
    if lo is not None:
        ex = ex[ex["strike"] >= lo]
    if hi is not None:
        ex = ex[ex["strike"] <= hi]
    if bucket:
        ex = ex.assign(strike=np.round(ex["strike"] / bucket) * bucket)
    ks = np.sort(ex["strike"].unique())
    exps = np.sort(ex["expiry"].unique())
    out: dict = {"strikes": [float(k) for k in ks],
                 "expiries": [pd.Timestamp(e).strftime("%Y-%m-%d") for e in exps],
                 "dte": timeutil.dte(exps, ctx.asof), "greeks": {}}
    for side in ("call", "put"):
        sub = ex[ex["type"] == side]
        for gk in GREEKS:
            piv = (sub.pivot_table(index="strike", columns="expiry", values=gk, aggfunc="sum")
                   .reindex(index=ks, columns=exps))
            out["greeks"].setdefault(gk, {})[side] = [
                [None if not np.isfinite(v) else float(v) for v in row] for row in piv.to_numpy(float)]
    tot = {}
    for gk in GREEKS:
        c = float(full.loc[full["type"] == "call", gk].sum())
        p = float(full.loc[full["type"] == "put", gk].sum())
        tot[gk] = {"call": c, "put": p, "net": c + p}
    out["totals"] = tot
    # Neto por vencimiento de TODA la cadena (para filtrar vencimientos en la UI).
    by_exp = full.groupby("expiry")[list(GREEKS)].sum().reindex(exps)
    out["totals_by_expiry"] = {gk: [float(v) if np.isfinite(v) else None for v in by_exp[gk].to_numpy(float)]
                               for gk in GREEKS}
    return out


# ── forward y smile ──────────────────────────────────────────────────────────
def _mid(chain: pd.DataFrame) -> pd.Series:
    bid = pd.to_numeric(chain.get("bid"), errors="coerce")
    ask = pd.to_numeric(chain.get("ask"), errors="coerce")
    mid = (bid + ask) / 2.0
    return mid.where((bid > 0) & (ask > 0) & (ask >= bid))


def forward(sub: pd.DataFrame, spot: float, t: float, r: float, q: float,
            band: float = 0.05) -> tuple[float, str]:
    """Forward de un vencimiento por paridad put-call con la propia cadena:
        F = K + e^{rT}·(C − P)
    mediana sobre strikes a ±`band` del spot con mid bid/ask de call Y put
    (≥ 3 pares). Si no hay cotizaciones: F = S·e^{(r−q)T} ('carry')."""
    s = sub.assign(px=_mid(sub))
    s = s[(s["strike"] >= spot * (1 - band)) & (s["strike"] <= spot * (1 + band)) & (s["px"] > 0)]
    piv = s.pivot_table(index="strike", columns=s["type"].str.lower(), values="px", aggfunc="mean")
    if "call" in piv and "put" in piv:
        piv = piv.dropna(subset=["call", "put"])
        if len(piv) >= 3:
            f = piv.index.to_numpy(float) + np.exp(r * t) * (piv["call"] - piv["put"]).to_numpy(float)
            f = f[np.isfinite(f) & (f > 0)]
            if len(f) >= 3:
                med = float(np.median(f))
                if abs(med / spot - 1) < 0.1:
                    return med, "parity"
    return float(spot * np.exp((r - q) * t)), "carry"


def _interp(x: np.ndarray, y: np.ndarray, x0: float) -> float | None:
    """Interpolación lineal SOLO si x0 queda entre dos puntos reales (sin extrapolar)."""
    ok = np.isfinite(x) & np.isfinite(y)
    x, y = x[ok], y[ok]
    if len(x) < 2:
        return None
    o = np.argsort(x)
    x, y = x[o], y[o]
    if x0 < x[0] or x0 > x[-1]:
        return None
    return float(np.interp(x0, x, y))


def despike(k: np.ndarray, iv: np.ndarray, win: int = 7, n_mad: float = 4.0, floor: float = 0.03) -> np.ndarray:
    """Máscara de puntos SIN pico: un punto cuya IV se aparta de la mediana de
    sus `win` vecinos (ordenados por k) más de max(n_mad·MAD, floor) es un precio
    viejo o erróneo, no forma del smile (Hampel). Con < 5 puntos no se filtra."""
    n = len(iv)
    keep = np.ones(n, dtype=bool)
    if n < 5:
        return keep
    o = np.argsort(k)
    v = iv[o]
    h = win // 2
    for i in range(n):
        w = np.r_[v[max(0, i - h):i], v[i + 1:i + h + 1]]       # vecinos, sin el propio punto
        med = np.median(w)
        mad = 1.4826 * np.median(np.abs(w - med))
        if abs(v[i] - med) > max(n_mad * mad, floor):
            keep[o[i]] = False
    return keep


def smile_by_expiry(chain: pd.DataFrame, ctx: ChainContext) -> list[dict]:
    """Smile OTM por vencimiento con sus métricas de skew.

    Por cada vencimiento:
      points: strike, k = ln(K/F), iv, delta (BSM con su propia IV), lado.
      atm_iv: IV interpolada en k = 0 (en el forward).
      iv_p25 / iv_c25: IV en Δput = −0,25 / Δcall = +0,25 (interpolada en delta).
      rr25 = iv_c25 − iv_p25 (risk reversal; < 0 = puts más caras = skew bajista).
      bf25 = (iv_c25 + iv_p25)/2 − atm_iv (butterfly; curvatura del smile).
      Ídem 10Δ. Sin dos puntos reales a cada lado del objetivo → None (no se extrapola)."""
    df = chain.copy()
    df["expiry"] = pd.to_datetime(df["expiry"])
    src = df["iv_source"] if "iv_source" in df.columns else pd.Series(
        np.where(df.get("iv_imputed", False), "median", "vendor"), index=df.index)
    df = df[src.isin(REAL_IV_SOURCES) & np.isfinite(df["iv"]) & (df["iv"] > 0)]
    if "bid" in df.columns:          # cotización explícita a 0 = sin mercado real
        b = pd.to_numeric(df["bid"], errors="coerce")
        a = pd.to_numeric(df["ask"], errors="coerce") if "ask" in df.columns else pd.Series(np.nan, index=df.index)
        df = df[~(b == 0)]
        # IV calculada desde el ÚLTIMO precio (sin bid/ask): solo si el contrato
        # negoció hoy; si no, ese precio puede ser de otra sesión (con otro spot).
        if "iv_source" in df.columns and "volume" in df.columns:
            from_last = (df["iv_source"] == "quotes") & ~((b > 0) & (a > 0)).reindex(df.index, fill_value=False)
            df = df[~(from_last & ~(pd.to_numeric(df["volume"], errors="coerce").fillna(0) > 0))]
    out = []
    for exp, sub in df.groupby("expiry"):
        t = float(timeutil.year_fraction([exp], ctx.asof)[0])
        F, fsrc = forward(chain[pd.to_datetime(chain["expiry"]) == exp], ctx.spot, t, ctx.r, ctx.q)
        typ = sub["type"].str.lower()
        otm = sub[((typ == "put") & (sub["strike"] < F)) | ((typ == "call") & (sub["strike"] >= F))]
        # Un punto por strike y lado (p. ej. NDX y NDXP en la misma fecha): mediana.
        otm = (otm.assign(type=otm["type"].str.lower())
               .groupby(["strike", "type"], as_index=False)["iv"].median().sort_values("strike"))
        if len(otm) < 3:
            continue
        kk = np.log(otm["strike"].to_numpy(float) / F)
        ok = despike(kk, otm["iv"].to_numpy(float))
        n_out = int((~ok).sum())
        otm = otm[ok]
        if len(otm) < 3:
            continue
        K = otm["strike"].to_numpy(float)
        iv = otm["iv"].to_numpy(float)
        kind = otm["type"].str.lower().to_numpy()
        dc = greeks.delta(ctx.spot, K, t, ctx.r, iv, ctx.q, "call")
        dp = greeks.delta(ctx.spot, K, t, ctx.r, iv, ctx.q, "put")
        d = np.where(kind == "call", dc, dp)
        k = np.log(K / F)
        is_c, is_p = kind == "call", kind == "put"
        atm = _interp(k, iv, 0.0)
        m = {}
        for lvl in (25, 10):
            x = lvl / 100.0
            ivc = _interp(d[is_c], iv[is_c], x)
            ivp = _interp(d[is_p], iv[is_p], -x)
            m[f"iv_c{lvl}"], m[f"iv_p{lvl}"] = ivc, ivp
            m[f"rr{lvl}"] = (ivc - ivp) if ivc is not None and ivp is not None else None
            m[f"bf{lvl}"] = ((ivc + ivp) / 2 - atm) if None not in (ivc, ivp, atm) else None
        out.append({
            "expiry": pd.Timestamp(exp).strftime("%Y-%m-%d"),
            "dte": timeutil.dte([exp], ctx.asof)[0], "t": t,
            "forward": F, "forward_source": fsrc, "atm_iv": atm, "outliers": n_out, **m,
            "points": {"strike": K.tolist(), "k": k.tolist(), "iv": iv.tolist(),
                       "delta": d.tolist(), "side": kind.tolist()},
        })
    return out


def term_structure(smiles: list[dict]) -> list[dict]:
    """ATM y skew por vencimiento + volatilidad forward entre vencimientos:
        σ_fwd(T1,T2) = sqrt((σ2²·T2 − σ1²·T1) / (T2 − T1))
    Varianza forward negativa = arbitraje de calendario en las cotizaciones
    → None y `calendar_arb: true` (se avisa, no se corrige)."""
    rows = []
    prev = None
    for s in smiles:
        row = {k: s.get(k) for k in ("expiry", "dte", "t", "forward", "atm_iv", "rr25", "bf25", "rr10", "bf10")}
        row["fwd_vol"], row["calendar_arb"] = None, False
        if prev is not None and s.get("atm_iv") and prev.get("atm_iv") and s["t"] > prev["t"]:
            var = (s["atm_iv"] ** 2 * s["t"] - prev["atm_iv"] ** 2 * prev["t"]) / (s["t"] - prev["t"])
            if var > 0:
                row["fwd_vol"] = float(np.sqrt(var))
            else:
                row["calendar_arb"] = True
        if s.get("atm_iv"):
            prev = s
        rows.append(row)
    return rows


def constant_maturity(smiles: list[dict], days: int) -> dict | None:
    """Métricas a vencimiento constante (p. ej. 7 o 30 días) para comparar en el
    tiempo aunque los vencimientos cambien: ATM interpolada en VARIANZA TOTAL
    (σ²T lineal en T), RR/BF linealmente en T. Sin vencimientos a ambos lados → None."""
    pts = [s for s in smiles if s.get("atm_iv")]
    if len(pts) < 2:
        return None
    T = days / 365.0
    ts = np.array([s["t"] for s in pts])
    if T < ts.min() or T > ts.max():
        return None
    w = np.array([s["atm_iv"] ** 2 * s["t"] for s in pts])
    out = {"days": days, "atm_iv": float(np.sqrt(np.interp(T, ts, w) / T))}
    for key in ("rr25", "bf25"):
        sel = [(s["t"], s[key]) for s in pts if s.get(key) is not None]
        out[key] = (float(np.interp(T, [a for a, _ in sel], [b for _, b in sel]))
                    if len(sel) >= 2 and sel[0][0] <= T <= sel[-1][0] else None)
    return out
