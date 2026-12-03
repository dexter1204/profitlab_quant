"""Dealer exposures (GEX / DEX / VEX / vanna / charm) from an option chain.

Sign convention: dealers are assumed short customer calls and long customer
puts. This is the same convention used by SpotGamma / MenthorQ and yields a
positive-GEX "long gamma" regime near ATM when call open interest dominates.

The chain schema (a pandas DataFrame) has these columns:

    strike : float          strike price
    expiry : pd.Timestamp   expiration
    type   : {"call","put"} option type
    oi     : float          open interest (contracts)
    iv     : float          implied vol (decimal, e.g. 0.22)
    bid, ask, last : float  optional, ignored by exposures
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from . import greeks
from . import timeutil

CONTRACT_MULT = 100.0  # US equity options (por defecto si la cadena no trae `mult`)

# Convenciones de DEX (ver METODOLOGIA.md §DEX). El signo de la posición de los
# dealers NO es observable en el open interest: cualquier "DEX de dealers" es un
# SUPUESTO. Por eso la vista por defecto es la delta neta del OI, que no supone nada.
DEX_CONVENTIONS = {
    # Σ Δ·OI·mult·S con el signo propio de cada opción (calls +, puts −):
    # delta neta del interés abierto, sin suponer quién está largo o corto.
    "oi_net": "Delta neta del open interest (Σ Δ·OI·mult·S; calls +, puts −). "
              "No supone quién está largo o corto.",
    # Mismo supuesto que el GEX: dealers LARGOS en calls y CORTOS en puts.
    # Con un signo fijo por tipo, la exposición resulta de un solo signo por
    # construcción (aquí ≥ 0); lo informativo es su magnitud por strike.
    "dealer": "SUPUESTO de dealers largos en calls y cortos en puts (coherente "
              "con el GEX). Estimación, no posición observada.",
}
DEFAULT_DEX_CONVENTION = "oi_net"


@dataclass
class ChainContext:
    spot: float
    asof: pd.Timestamp
    r: float = 0.045  # continuously-compounded risk-free
    q: float = 0.0    # continuously-compounded dividend yield
    # When True, use the vendor's own greeks (Polygon's `gamma`/`delta`
    # columns) instead of recomputing them with Black-Scholes. Keeps the
    # numbers identical to other Polygon-based tools. Falls back to the BS
    # recompute per-contract wherever a vendor greek is missing/NaN.
    use_vendor_greeks: bool = False
    # Convención del DEX: "oi_net" (por defecto) | "dealer" — ver DEX_CONVENTIONS.
    dex_convention: str = DEFAULT_DEX_CONVENTION


def _time_to_expiry(expiries: pd.Series, asof: pd.Timestamp) -> np.ndarray:
    """T en años hasta las 16:00 NY del vencimiento (ver profitlab.timeutil)."""
    return timeutil.year_fraction(expiries, asof)


def _mult(chain: pd.DataFrame) -> np.ndarray:
    """Multiplicador por contrato: `mult` de la cadena (acciones por contrato,
    p. ej. contratos ajustados por splits) o 100 si el proveedor no lo da."""
    if "mult" in chain.columns:
        m = pd.to_numeric(chain["mult"], errors="coerce").to_numpy(dtype=float)
        return np.where(np.isfinite(m) & (m > 0), m, CONTRACT_MULT)
    return np.full(len(chain), CONTRACT_MULT)


def _dealer_sign(kind: pd.Series) -> np.ndarray:
    """+1 for calls (dealer short call), -1 for puts (dealer long put)."""
    return np.where(kind.str.lower() == "call", 1.0, -1.0)


def _prep(chain: pd.DataFrame, ctx: ChainContext):
    t = _time_to_expiry(chain["expiry"], ctx.asof)
    kind = chain["type"].str.lower().to_numpy()
    strike = chain["strike"].to_numpy(dtype=float)
    iv = chain["iv"].to_numpy(dtype=float)
    oi = chain["oi"].to_numpy(dtype=float)
    is_call = kind == "call"
    return t, is_call, strike, iv, oi


def _vendor_col(chain: pd.DataFrame, name: str) -> np.ndarray | None:
    """Return a chain greek column as floats, or None if absent."""
    if name not in chain.columns:
        return None
    return pd.to_numeric(chain[name], errors="coerce").to_numpy(dtype=float)


def gex_per_contract(chain: pd.DataFrame, ctx: ChainContext) -> np.ndarray:
    """GEX per contract in dollars per 1% move in spot.

    GEX = gamma * multiplier * spot^2 * 0.01, signed by dealer position.
    """
    t, is_call, strike, iv, _ = _prep(chain, ctx)
    g = greeks.gamma(ctx.spot, strike, t, ctx.r, iv, ctx.q)
    if ctx.use_vendor_greeks:
        vg = _vendor_col(chain, "gamma")
        if vg is not None:
            g = np.where(np.isfinite(vg), vg, g)   # BS fallback where missing
    sign = np.where(is_call, 1.0, -1.0)
    return sign * g * _mult(chain) * ctx.spot * ctx.spot * 0.01


def dex_per_contract(chain: pd.DataFrame, ctx: ChainContext) -> np.ndarray:
    """DEX per contract in dollar-delta (delta * multiplier * spot), con la
    convención `ctx.dex_convention` (ver DEX_CONVENTIONS)."""
    t, is_call, strike, iv, _ = _prep(chain, ctx)
    d_call = greeks.delta(ctx.spot, strike, t, ctx.r, iv, ctx.q, "call")
    d_put = greeks.delta(ctx.spot, strike, t, ctx.r, iv, ctx.q, "put")
    d = np.where(is_call, d_call, d_put)
    if ctx.use_vendor_greeks:
        vd = _vendor_col(chain, "delta")   # vendor delta is already call/put-signed
        if vd is not None:
            d = np.where(np.isfinite(vd), vd, d)
    conv = ctx.dex_convention if ctx.dex_convention in DEX_CONVENTIONS else DEFAULT_DEX_CONVENTION
    if conv == "dealer":
        # Dealer largo call → +Δcall; dealer corto put → −Δput (mismo supuesto que el GEX).
        sign = np.where(is_call, 1.0, -1.0)
    else:
        # Delta neta del OI: el delta con su propio signo (calls > 0, puts < 0).
        sign = np.ones(len(d))
    return sign * d * _mult(chain) * ctx.spot


def _by_strike(chain: pd.DataFrame, values: np.ndarray) -> pd.DataFrame:
    df = pd.DataFrame(
        {
            "strike": chain["strike"].to_numpy(dtype=float),
            "value": values * chain["oi"].to_numpy(dtype=float),
        }
    )
    return df.groupby("strike", as_index=False)["value"].sum().sort_values("strike")


def gex_by_strike(chain: pd.DataFrame, ctx: ChainContext) -> pd.DataFrame:
    return _by_strike(chain, gex_per_contract(chain, ctx)).rename(columns={"value": "gex"})


def dex_by_strike(chain: pd.DataFrame, ctx: ChainContext) -> pd.DataFrame:
    return _by_strike(chain, dex_per_contract(chain, ctx)).rename(columns={"value": "dex"})


def _by_strike_expiry(chain: pd.DataFrame, values: np.ndarray) -> pd.DataFrame:
    df = pd.DataFrame(
        {
            "strike": chain["strike"].to_numpy(dtype=float),
            "expiry": pd.to_datetime(chain["expiry"]),
            "value": values * chain["oi"].to_numpy(dtype=float),
        }
    )
    return (
        df.groupby(["strike", "expiry"], as_index=False)["value"].sum()
        .sort_values(["expiry", "strike"])
    )


def gex_by_strike_expiry(chain: pd.DataFrame, ctx: ChainContext) -> pd.DataFrame:
    """Long-form GEX with strike × expiry granularity (feeds the heat map)."""
    return _by_strike_expiry(chain, gex_per_contract(chain, ctx)).rename(columns={"value": "gex"})


def dex_by_strike_expiry(chain: pd.DataFrame, ctx: ChainContext) -> pd.DataFrame:
    return _by_strike_expiry(chain, dex_per_contract(chain, ctx)).rename(columns={"value": "dex"})


def _greek_by_strike(chain: pd.DataFrame, ctx: ChainContext, name: str) -> pd.DataFrame:
    # Misma convención que el DEX (ctx.dex_convention); antes vanna/charm usaban
    # el signo opuesto al GEX. Unidades en options_analytics.UNITS.
    from . import options_analytics as oa
    ex = oa.contract_exposures(chain, ctx, ctx.dex_convention)
    return ex.groupby("strike", as_index=False)[name].sum().sort_values("strike")


def vanna_by_strike(chain: pd.DataFrame, ctx: ChainContext) -> pd.DataFrame:
    """USD de delta por 1 punto de volatilidad, por strike."""
    return _greek_by_strike(chain, ctx, "vanna")


def charm_by_strike(chain: pd.DataFrame, ctx: ChainContext) -> pd.DataFrame:
    """USD de delta por día natural, por strike."""
    return _greek_by_strike(chain, ctx, "charm")


def delta_surface(
    ctx: ChainContext,
    strike: float,
    iv: float,
    spot_min: float | None = None,
    spot_max: float | None = None,
    days_max: int = 60,
    n_spot: int = 60,
    n_time: int = 45,
    kind: str = "call",
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Black-Scholes delta grid over (spot, time-to-expiry) at fixed strike and IV.

    Returns (spot_axis, days_axis, delta_grid) with delta_grid shape
    (n_time, n_spot). Delta is dimensionless in [-1, 1]; multiply by
    contract multiplier × spot outside if you want dollar-delta per contract.
    """
    from . import greeks

    spot_min = spot_min if spot_min is not None else ctx.spot * 0.85
    spot_max = spot_max if spot_max is not None else ctx.spot * 1.15
    spot_axis = np.linspace(spot_min, spot_max, n_spot)
    days_axis = np.linspace(1.0, float(days_max), n_time)
    t_axis = days_axis / 365.0

    S, T = np.meshgrid(spot_axis, t_axis)
    grid = greeks.delta(S, strike, T, ctx.r, iv, ctx.q, kind=kind)
    return spot_axis, days_axis, np.asarray(grid, dtype=float)


def oi_by_strike_expiry(chain: pd.DataFrame) -> pd.DataFrame:
    """Long-form OI grid with a `net_oi` (call OI minus put OI) column
    suitable for the OI heat map."""
    df = chain.copy()
    df["expiry"] = pd.to_datetime(df["expiry"])
    signed = df.assign(
        call_oi=np.where(df["type"].str.lower() == "call", df["oi"], 0.0),
        put_oi=np.where(df["type"].str.lower() == "put", df["oi"], 0.0),
    )
    grouped = (
        signed.groupby(["strike", "expiry"], as_index=False)
        [["call_oi", "put_oi"]].sum()
    )
    grouped["net_oi"] = grouped["call_oi"] - grouped["put_oi"]
    grouped["total_oi"] = grouped["call_oi"] + grouped["put_oi"]
    return grouped.sort_values(["expiry", "strike"])


def pct_oi_by_strike_expiry(chain: pd.DataFrame) -> pd.DataFrame:
    """Share of total OI at each strike/expiry cell — for the "% OI" tab."""
    grid = oi_by_strike_expiry(chain).copy()
    total = float(grid["total_oi"].sum()) or 1.0
    grid["pct_total_oi"] = grid["total_oi"] / total
    grid["pct_net_oi"] = grid["net_oi"] / total
    return grid


def iv_by_expiry(chain: pd.DataFrame, spot: float, atm_window: int = 3) -> pd.DataFrame:
    """ATM implied-vol per expiry (median IV over the `atm_window` strikes
    nearest to spot) — powers the VOLATILITY DRIFT term-structure chart."""
    df = chain.copy()
    df["expiry"] = pd.to_datetime(df["expiry"])
    out = []
    for exp, sub in df.groupby("expiry"):
        near = sub.iloc[(sub["strike"] - spot).abs().argsort()].head(atm_window * 2)
        atm_iv = float(np.nanmedian(near["iv"]))
        call_iv = float(np.nanmedian(near.loc[near["type"].str.lower() == "call", "iv"]))
        put_iv = float(np.nanmedian(near.loc[near["type"].str.lower() == "put", "iv"]))
        out.append({
            "expiry": exp, "atm_iv": atm_iv,
            "call_iv": call_iv, "put_iv": put_iv,
            "skew": (put_iv - call_iv) if np.isfinite(put_iv - call_iv) else 0.0,
        })
    df_out = pd.DataFrame(out).sort_values("expiry")
    # Días desde HOY (NY); antes se medía desde el primer vencimiento.
    df_out["dte"] = timeutil.dte(df_out["expiry"])
    return df_out


def iv_surface(chain: pd.DataFrame, spot: float,
               strike_window: int = 20) -> pd.DataFrame:
    """Wide grid of IV per (strike × expiry) — feeds the 3-D vol surface."""
    df = chain.copy()
    df["expiry"] = pd.to_datetime(df["expiry"])
    strikes = np.sort(df["strike"].unique())
    step = float(np.median(np.diff(strikes))) if len(strikes) > 1 else 1.0
    lo, hi = spot - strike_window * step, spot + strike_window * step
    df = df[(df["strike"] >= lo) & (df["strike"] <= hi)]
    grid = (
        df.groupby(["strike", "expiry"], as_index=False)["iv"].median()
    )
    return grid


def net_drift(chain: pd.DataFrame, ctx: ChainContext,
              spot_pct: float = 0.05, n: int = 61) -> pd.DataFrame:
    """Dealer net-delta drift profile: total dealer delta if spot moved
    from `spot*(1-spot_pct)` to `spot*(1+spot_pct)`. Slope tells you where
    dealer hedging pressure amplifies (short-gamma) or dampens (long-gamma)
    price moves.

    Fully vectorized: builds a (n_spot × n_contract) grid of deltas once
    instead of looping over spots. Measured ~1.6× faster on a 1.7k-
    contract demo chain at n=81; the gain scales with n_spot and chain
    size — reserve the loop version for reference only.
    """
    from . import greeks

    spot_axis = np.linspace(ctx.spot * (1 - spot_pct), ctx.spot * (1 + spot_pct), n)
    t = _time_to_expiry(chain["expiry"], ctx.asof)                    # (m,)
    kind = chain["type"].str.lower().to_numpy()
    strike = chain["strike"].to_numpy(dtype=float)                    # (m,)
    iv = chain["iv"].to_numpy(dtype=float)                            # (m,)
    oi = chain["oi"].to_numpy(dtype=float)                            # (m,)
    is_call = kind == "call"                                          # (m,)

    # Broadcast: spot_axis[:, None] pairs each spot with every contract.
    S = spot_axis[:, None]                                            # (n, 1)
    K = strike[None, :]                                               # (1, m)
    T = t[None, :]                                                    # (1, m)
    IV = iv[None, :]                                                  # (1, m)

    d_call = greeks.delta(S, K, T, ctx.r, IV, ctx.q, "call")          # (n, m)
    d_put = greeks.delta(S, K, T, ctx.r, IV, ctx.q, "put")            # (n, m)
    d = np.where(is_call[None, :], d_call, d_put)                     # (n, m)
    sign = np.where(is_call[None, :], -1.0, 1.0)                      # (n, m)

    # Per-contract dollar-delta, weighted by OI, summed across contracts.
    contract_dd = sign * d * CONTRACT_MULT * S * oi[None, :]          # (n, m)
    profile = contract_dd.sum(axis=1)                                 # (n,)

    return pd.DataFrame({"spot": spot_axis, "net_delta": profile})


def totals(chain: pd.DataFrame, ctx: ChainContext) -> dict:
    return {
        "gex": float(gex_by_strike(chain, ctx)["gex"].sum()),
        "dex": float(dex_by_strike(chain, ctx)["dex"].sum()),
        "vanna": float(vanna_by_strike(chain, ctx)["vanna"].sum()),
        "charm": float(charm_by_strike(chain, ctx)["charm"].sum()),
    }
