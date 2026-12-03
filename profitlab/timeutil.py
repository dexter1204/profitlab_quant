"""Tiempo de mercado para las opciones: una sola convención para todo el motor.

Antes cada módulo calculaba T con `max(días, 1)/365` desde la medianoche UTC:
  · un 0DTE a las 10:00 se valoraba como si le quedara un día entero;
  · de 20:00 a 24:00 ET la fecha UTC ya es "mañana" → el vencimiento de hoy y el
    de mañana salían ambos con dte = 0 (filas duplicadas en el Espectro);
  · tras el cierre, el 0DTE ya vencido seguía en la cadena.

Convención actual (documentada en METODOLOGIA.md):
  · Un vencimiento expira a las 16:00 hora de Nueva York de su fecha
    (opciones PM-settled de acciones/ETF y SPXW/NDXP diarias).
  · T (años) = (cierre del vencimiento − ahora) / 365 días naturales, con un
    mínimo de `PROFITLAB_MIN_T_HOURS` horas (1 h por defecto) para que la gamma
    de un contrato a minutos del cierre no diverja (Γ ∝ 1/√T).
  · dte (días) = fecha del vencimiento − fecha de HOY en Nueva York.
  · Un vencimiento cuyo cierre ya pasó se excluye de los cálculos.

Los timestamps del motor son naive en UTC (como `pd.Timestamp.now("UTC")
.tz_localize(None)`); las fechas de vencimiento son naive (00:00 de su día).
"""

from __future__ import annotations

import os

import numpy as np
import pandas as pd

MARKET_TZ = "America/New_York"
CLOSE_HOUR = 16
YEAR_DAYS = 365.0


def min_t_years() -> float:
    hours = float(os.environ.get("PROFITLAB_MIN_T_HOURS", "1"))
    return max(hours, 1e-6) / 24.0 / YEAR_DAYS


def now_utc() -> pd.Timestamp:
    """Ahora, naive UTC (la referencia temporal de todo el motor)."""
    return pd.Timestamp.now("UTC").tz_localize(None)


def today_ny(asof: pd.Timestamp | None = None) -> pd.Timestamp:
    """Fecha de hoy en Nueva York (naive, 00:00)."""
    a = (asof if asof is not None else now_utc())
    return pd.Timestamp(a).tz_localize("UTC").tz_convert(MARKET_TZ).tz_localize(None).normalize()


def expiry_close_utc(expiries) -> pd.Series:
    """Momento de expiración (16:00 NY de cada fecha) en naive UTC."""
    d = pd.to_datetime(pd.Series(expiries)).dt.normalize()
    close_ny = (d + pd.Timedelta(hours=CLOSE_HOUR)).dt.tz_localize(MARKET_TZ)
    return close_ny.dt.tz_convert("UTC").dt.tz_localize(None)


def year_fraction(expiries, asof: pd.Timestamp | None = None) -> np.ndarray:
    """T en años hasta el cierre de cada vencimiento, con el mínimo configurado."""
    a = pd.Timestamp(asof if asof is not None else now_utc())
    secs = (expiry_close_utc(expiries) - a).dt.total_seconds().to_numpy(dtype=float)
    return np.maximum(secs / 86400.0 / YEAR_DAYS, min_t_years())


def dte(expiries, asof: pd.Timestamp | None = None) -> list[int]:
    """Días naturales entre hoy (Nueva York) y cada vencimiento (≥ 0)."""
    t0 = today_ny(asof)
    d = pd.to_datetime(pd.Series(expiries)).dt.normalize()
    return [int(max(x, 0)) for x in (d - t0).dt.days.tolist()]


def is_expired(expiries, asof: pd.Timestamp | None = None) -> np.ndarray:
    """True para los vencimientos cuyo cierre (16:00 NY) ya pasó."""
    a = pd.Timestamp(asof if asof is not None else now_utc())
    return (expiry_close_utc(expiries) <= a).to_numpy()


def after_close_ny(asof: pd.Timestamp | None = None) -> bool:
    """¿Ya pasó el cierre de hoy en Nueva York?"""
    a = pd.Timestamp(asof if asof is not None else now_utc())
    ny = a.tz_localize("UTC").tz_convert(MARKET_TZ)
    return ny.hour >= CLOSE_HOUR
