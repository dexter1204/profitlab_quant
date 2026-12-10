"""Curva oficial de rendimientos del Tesoro de EE. UU. (Market Data Light · Bonos).

Fuente OFICIAL (se puede citar): U.S. Department of the Treasury — «Daily
Treasury Par Yield Curve Rates». CSV público por año:

    https://home.treasury.gov/resource-center/data-chart-center/interest-rates/
        daily-treasury-rates.csv/{AÑO}/all?type=daily_treasury_yield_curve
        &field_tdr_date_value={AÑO}&page&_format=csv

Formato verificado (descargado el 2026-12-09):

    Date,"1 Mo","1.5 Month","2 Mo","3 Mo","4 Mo","6 Mo","1 Yr","2 Yr","3 Yr","5 Yr","7 Yr","10 Yr","20 Yr","30 Yr"
    12/09/2026,4.30,4.33,4.35,4.38,4.48,4.54,4.70,4.78,4.74,4.78,4.84,4.92,5.35,5.31

  · Una fila por día hábil, la más reciente PRIMERO; fecha MM/DD/AAAA.
  · Valores = RENDIMIENTO (%) par, no precio del bono. Las columnas cambian con
    los años (el 4 meses entra en 2022, el 1,5 meses en 2025): se leen por
    nombre, nunca por posición. Celda vacía o "N/A" = sin dato (NaN, no se rellena).
  · Hora del dato: el Tesoro toma las cotizaciones de cierre de aprox. las
    15:30 de Nueva York → `asof` de una fecha = esa fecha a las 15:30 ET.

Partes puras (parser, curvas comparadas, diferenciales) sin red: se prueban con
un fixture real en tests/fixtures/. La descarga lleva caché por año (el año en
curso se refresca cada TREASURY_TTL s; los cerrados casi nunca) y, si el Tesoro
no responde, se sirve la última copia buena marcada como `stale`.
"""

from __future__ import annotations

import io
import logging
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd

log = logging.getLogger("profitlab.treasury")

SOURCE_NAME = "Departamento del Tesoro de EE. UU. — Daily Treasury Par Yield Curve Rates"
SOURCE_PAGE = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
               "TextView?type=daily_treasury_yield_curve")
CSV_URL = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
           "daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
           "&field_tdr_date_value={year}&page&_format=csv")

NY = "America/New_York"
CLOSE_HOUR, CLOSE_MIN = 15, 30          # hora de referencia del dato oficial (ET)

# Plazos en orden de la curva: clave → (etiqueta, años para el eje X).
TENORS: dict[str, tuple[str, float]] = {
    "1M": ("1 mes", 1 / 12), "1.5M": ("1,5 meses", 1.5 / 12), "2M": ("2 meses", 2 / 12),
    "3M": ("3 meses", 0.25), "4M": ("4 meses", 4 / 12), "6M": ("6 meses", 0.5),
    "1Y": ("1 año", 1.0), "2Y": ("2 años", 2.0), "3Y": ("3 años", 3.0), "5Y": ("5 años", 5.0),
    "7Y": ("7 años", 7.0), "10Y": ("10 años", 10.0), "20Y": ("20 años", 20.0), "30Y": ("30 años", 30.0),
}

_HDR = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(mo|mos|month|months|yr|yrs|year|years|wk|wks|week|weeks)\s*$", re.I)


class TreasuryFormatError(ValueError):
    """El CSV no tiene el formato esperado (sin columna Date o sin plazos)."""


class TreasuryUnavailable(RuntimeError):
    """El Tesoro no respondió y no hay copia en caché."""


def tenor_key(header: str) -> Optional[str]:
    """'10 Yr' → '10Y' · '1.5 Month' → '1.5M' · '3 Mo' → '3M'. None si no es un plazo."""
    m = _HDR.match(str(header or "").strip().strip('"'))
    if not m:
        return None
    num, unit = m.group(1), m.group(2).lower()
    if num.endswith(".0"):
        num = num[:-2]
    if unit.startswith(("wk", "week")):
        return None                      # semanas: fuera de esta curva
    key = f"{num}{'M' if unit.startswith('mo') else 'Y'}"
    return key if key in TENORS else None


def parse_csv(text: str) -> pd.DataFrame:
    """CSV oficial → DataFrame indexado por fecha (ascendente), columnas = plazos
    presentes en el orden de TENORS, valores en % (float, NaN = sin dato)."""
    try:
        raw = pd.read_csv(io.StringIO(text or ""), dtype=str, keep_default_na=False)
    except Exception as e:  # noqa: BLE001 — CSV ilegible
        raise TreasuryFormatError(f"CSV ilegible ({type(e).__name__})") from None
    cols = {c: c.strip().strip('"') for c in raw.columns}
    date_col = next((c for c, n in cols.items() if n.lower() == "date"), None)
    if date_col is None:
        raise TreasuryFormatError("Falta la columna Date")
    mapping = {c: k for c, n in cols.items() if (k := tenor_key(n))}
    if not mapping:
        raise TreasuryFormatError("Sin columnas de plazos")
    dates = pd.to_datetime(raw[date_col].str.strip(), format="%m/%d/%Y", errors="coerce")
    out = pd.DataFrame(index=pd.DatetimeIndex(dates, name="date"))
    for c, k in mapping.items():
        v = pd.to_numeric(raw[c].str.strip().replace({"N/A": "", "NA": ""}), errors="coerce").to_numpy(dtype=float)
        out[k] = np.where(np.isfinite(v), v, np.nan)
    out = out[out.index.notna()]
    out = out[~out.index.duplicated(keep="first")].sort_index()
    ordered = [k for k in TENORS if k in out.columns]
    return out[ordered].dropna(how="all")


def merge_years(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """Une los CSV de varios años (columnas = unión, en orden de TENORS)."""
    frames = [f for f in frames if f is not None and len(f)]
    if not frames:
        return pd.DataFrame(columns=list(TENORS))
    df = pd.concat(frames, axis=0, sort=False)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df[[k for k in TENORS if k in df.columns]]


# ── Utilidades puras ────────────────────────────────────────────────────────
def date_asof(d: pd.Timestamp) -> int:
    """Fecha del dato oficial → epoch s (UTC real) de las 15:30 ET de ese día."""
    ts = pd.Timestamp(year=d.year, month=d.month, day=d.day, hour=CLOSE_HOUR, minute=CLOSE_MIN)
    return int(ts.tz_localize(NY).timestamp())


def date_wall(d: pd.Timestamp) -> int:
    """Fecha → segundos de la fecha a las 00:00 interpretada como UTC (convención
    de las velas diarias del terminal: así se alinean por fecha con el mercado)."""
    return int(pd.Timestamp(year=d.year, month=d.month, day=d.day).timestamp())


def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def row_on_or_before(df: pd.DataFrame, target: pd.Timestamp) -> Optional[pd.Series]:
    """Última fila con fecha ≤ target (sin interpolar). None si no hay."""
    sub = df[df.index <= target]
    return sub.iloc[-1] if len(sub) else None


COMPARE = (("today", "Hoy", None), ("1W", "Hace 1 semana", pd.DateOffset(weeks=1)),
           ("1M", "Hace 1 mes", pd.DateOffset(months=1)), ("1Y", "Hace 1 año", pd.DateOffset(years=1)))


def curve_points(row: pd.Series) -> list[dict]:
    pts = []
    for k in TENORS:
        if k in row.index and (v := _num(row[k])) is not None:
            pts.append({"tenor": k, "label": TENORS[k][0], "years": round(TENORS[k][1], 4), "yield": v})
    return pts


def compare_curves(df: pd.DataFrame) -> list[dict]:
    """Curva de hoy (último día publicado) frente a 1 semana / 1 mes / 1 año
    antes. Cada curva lleva su fecha REAL (el último día hábil ≤ objetivo)."""
    if not len(df):
        return []
    last = df.index[-1]
    out = []
    for key, label, off in COMPARE:
        row = df.iloc[-1] if off is None else row_on_or_before(df, last - off)
        if row is None:
            continue
        d = pd.Timestamp(row.name)
        out.append({"key": key, "label": label, "date": d.strftime("%Y-%m-%d"),
                    "asof": date_asof(d), "points": curve_points(row)})
    return out


def spread_bp(df: pd.DataFrame, long: str, short: str) -> pd.Series:
    """Diferencial long − short en PUNTOS BÁSICOS (1 pb = 0,01 %). NaN si falta un lado."""
    if long not in df.columns or short not in df.columns:
        return pd.Series(dtype=float)
    return ((df[long] - df[short]) * 100.0).round(4).dropna()


def change_bp(series: pd.Series, periods: int = 1) -> Optional[float]:
    """Variación en pb entre la última observación y la de `periods` antes."""
    s = series.dropna()
    if len(s) <= periods:
        return None
    return round(float((s.iloc[-1] - s.iloc[-1 - periods]) * 100.0), 4)


def change_bp_since(series: pd.Series, offset: pd.DateOffset) -> Optional[float]:
    """Variación en pb frente al último dato con fecha ≤ (última fecha − offset)."""
    s = series.dropna()
    if len(s) < 2:
        return None
    prev = s[s.index <= s.index[-1] - offset]
    if not len(prev):
        return None
    return round(float((s.iloc[-1] - prev.iloc[-1]) * 100.0), 4)


# ── Descarga con caché ──────────────────────────────────────────────────────
@dataclass
class _Year:
    df: Optional[pd.DataFrame] = None
    fetched_at: float = 0.0
    err_at: float = 0.0
    last_modified: Optional[str] = None


_YEARS: dict[int, _Year] = {}
_LOCK = threading.Lock()                 # una descarga a la vez (single-flight)
ERROR_BACKOFF = 60.0


def _ttl_current() -> float:
    try:
        return max(60.0, float(os.environ.get("TREASURY_TTL", "1800")))
    except ValueError:
        return 1800.0


TTL_CLOSED_YEAR = 12 * 3600.0


def _download(year: int) -> tuple[str, Optional[str]]:
    import requests
    r = requests.get(CSV_URL.format(year=year), timeout=20,
                     headers={"User-Agent": "ProfitLab/1.0 (+https://profitlab.app)", "Accept": "text/csv"})
    r.raise_for_status()
    return r.text, r.headers.get("Last-Modified")


def _year(year: int, current: bool, now: float, fetch=_download) -> _Year:
    e = _YEARS.setdefault(year, _Year())
    ttl = _ttl_current() if current else TTL_CLOSED_YEAR
    if e.df is not None and now - e.fetched_at < ttl:
        return e
    if now - e.err_at < ERROR_BACKOFF:
        return e
    try:
        text, lm = fetch(year)
        df = parse_csv(text) if text.strip() else pd.DataFrame(columns=list(TENORS))
        e.df, e.fetched_at, e.err_at, e.last_modified = df, now, 0.0, lm
    except Exception as ex:  # noqa: BLE001 — se sirve la copia anterior si la hay
        e.err_at = now
        log.warning("treasury %s: %s", year, type(ex).__name__)
    return e


def load(years: int = 3, now: float | None = None, fetch=_download) -> dict:
    """Curva diaria de los últimos `years` años naturales (incluido el actual).

    Devuelve {df, fetched_at, last_modified, stale}. `stale` = el año en curso
    no se pudo refrescar y se sirve la copia anterior. Lanza TreasuryUnavailable
    si no hay ningún dato."""
    now = time.time() if now is None else now
    cur = pd.Timestamp(now, unit="s", tz="UTC").tz_convert(NY).year
    with _LOCK:
        entries = [(y, _year(y, y == cur, now, fetch)) for y in range(cur - years + 1, cur + 1)]
    df = merge_years([e.df for _, e in entries])
    if not len(df):
        raise TreasuryUnavailable("sin datos del Tesoro")
    cur_e = dict(entries)[cur]
    stale = cur_e.df is None or (now - cur_e.fetched_at) >= _ttl_current()
    return {"df": df, "fetched_at": max(e.fetched_at for _, e in entries),
            "last_modified": cur_e.last_modified, "stale": bool(stale)}


def clear_cache() -> None:
    with _LOCK:
        _YEARS.clear()
