"""Proveedor Massive para el Trading Terminal (oro, metales y forex al contado).

Se activa con variables de entorno (reutiliza la clave que ya usa el motor):
  TERMINAL_PROVIDER=massive        Massive para metales y forex; la fuente por
                                   defecto para el resto (índices, acciones, cripto…)
  POLYGON_API_KEY / POLYGON_BASE_URL   las mismas de las opciones
  TERMINAL_MASSIVE_MAX_LAG=20      minutos: si la última vela intradía de Massive
                                   es más vieja que esto y la fuente por defecto
                                   tiene algo más reciente, se usa la de defecto

Agregados: /v2/aggs/ticker/C:XAUUSD/range/{n}/{minute|hour|day}/{desde}/{hasta},
paginados con next_url. Velas diarias por día UTC. El volumen de divisas no es
negociado: el catálogo ya no lo muestra en metales ni forex.

La comprobación de antigüedad hace que activarlo nunca empeore lo que se ve: con
un plan que solo da datos del día anterior se sigue sirviendo la fuente por defecto.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import pandas as pd

from profitlab import terminal_data as td

log = logging.getLogger("profitlab.terminal.massive")

# Símbolo ProfitLab → ticker de Massive (divisas, prefijo C:).
MASSIVE_SYMBOLS: dict[str, str] = {
    "XAUUSD": "C:XAUUSD", "XAGUSD": "C:XAGUSD", "XPTUSD": "C:XPTUSD", "XPDUSD": "C:XPDUSD",
    **{s: f"C:{s}" for s in ("EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "NZDUSD", "USDCAD",
                             "EURGBP", "EURJPY", "GBPJPY", "USDMXN", "EURCHF", "AUDJPY", "EURAUD", "USDZAR")},
}
_REVERSE = {v: k for k, v in MASSIVE_SYMBOLS.items()}
PREFIX = "massive:"
RANGE = {"1m": (1, "minute"), "5m": (5, "minute"), "15m": (15, "minute"), "30m": (30, "minute"),
         "60m": (1, "hour"), "1d": (1, "day")}
STEP_S = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1d": 86400}
MAX_PAGES = 6
STALE_RECHECK = 600.0     # instrumento atrasado: 10 min en la fuente por defecto antes de volver a comparar
QUOTE_TZ = "Europe/London"  # día de la cotización igual que la fuente por defecto en forex


def _period_days(period: str) -> int:
    p = (period or "").strip().lower()
    try:
        if p == "max":
            return 365 * 25
        if p.endswith("mo"):
            return int(p[:-2]) * 31
        if p.endswith("y"):
            return int(p[:-1]) * 366
        if p.endswith("d"):
            return int(p[:-1])
    except ValueError:
        pass
    return 30


def aggs_to_frame(rows: list[dict]) -> pd.DataFrame:
    """Resultados de agregados → DataFrame [ts (UTC con zona), open, high, low, close, volume] (pura)."""
    out = []
    for r in rows or []:
        try:
            out.append((int(r["t"]), float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"]), float(r.get("v") or 0)))
        except (KeyError, TypeError, ValueError):
            continue
    if not out:
        return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
    df = pd.DataFrame(out, columns=["ts", "open", "high", "low", "close", "volume"])
    df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    return df.drop_duplicates(subset="ts", keep="last").sort_values("ts").reset_index(drop=True)


def _default_get(path: str, params: Optional[dict] = None) -> dict:
    from profitlab.data import polygon as pg
    return pg._get(path, params, _retries=1)


class MassiveProvider:
    """Massive para metales y forex; la fuente por defecto para el resto."""

    name = "massive"

    def __init__(self, get=None, fallback=None, now=None):
        self.enabled = get is not None or bool(os.environ.get("POLYGON_API_KEY", "").strip())
        self._get = get or _default_get
        self.fallback = fallback or td.DefaultProvider()
        self._now = now or time.time
        self._stale: dict[tuple, float] = {}
        self._lock = threading.Lock()

    def _max_lag(self) -> float:
        try:
            return max(1.0, float(os.environ.get("TERMINAL_MASSIVE_MAX_LAG", "20"))) * 60.0
        except ValueError:
            return 1200.0

    def symbol_for(self, inst: "td.Inst") -> str:
        m = MASSIVE_SYMBOLS.get(inst.symbol)
        return PREFIX + m if (self.enabled and m) else self.fallback.symbol_for(inst)

    def _fallback_symbol(self, ticker: str) -> str:
        return self.fallback.symbol_for(td.resolve(_REVERSE[ticker], allow_plain=False))

    def _fetch(self, ticker: str, interval: str, period: str) -> pd.DataFrame:
        if interval not in RANGE:
            raise ValueError("intervalo no admitido")
        mult, span = RANGE[interval]
        end = datetime.fromtimestamp(self._now(), timezone.utc).date() + timedelta(days=1)
        start = end - timedelta(days=_period_days(period) + 1)
        path = f"/v2/aggs/ticker/{ticker}/range/{mult}/{span}/{start.isoformat()}/{end.isoformat()}"
        params: Optional[dict] = {"adjusted": "true", "sort": "asc", "limit": 50000}
        rows: list[dict] = []
        for _ in range(MAX_PAGES):
            data = self._get(path, params) or {}
            rows.extend(data.get("results") or [])
            nxt = data.get("next_url")
            if not nxt:
                break
            path, params = nxt, None          # next_url ya trae sus parámetros
        df = aggs_to_frame(rows)
        if not len(df):
            raise td.NoData("vacío")
        return df

    def get_bars(self, symbol: str, interval: str, period: str) -> pd.DataFrame:
        if not symbol.startswith(PREFIX):
            return self.fallback.get_bars(symbol, interval, period)
        ticker = symbol[len(PREFIX):]
        now = self._now()
        # La decisión es POR INSTRUMENTO: si va atrasado, todas sus temporalidades
        # salen de la fuente por defecto (nunca contado en una y futuro en otra).
        with self._lock:
            stale_at = self._stale.get(ticker)
        if stale_at and now - stale_at < STALE_RECHECK:
            return self.fallback.get_bars(self._fallback_symbol(ticker), interval, period)
        try:
            df = self._fetch(ticker, interval, period)
        except Exception as e:  # noqa: BLE001 — sin datos o sin permiso: la fuente por defecto
            log.warning("terminal massive %s %s: %s", ticker, interval, type(e).__name__)
            return self.fallback.get_bars(self._fallback_symbol(ticker), interval, period)
        daily = interval == "1d"
        newest = df["ts"].iloc[-1]
        if daily:
            today = datetime.fromtimestamp(now, timezone.utc).date()
            fresh = newest.date() >= today
        else:
            fresh = now - newest.timestamp() <= self._max_lag() + STEP_S[interval]
        if fresh:
            return df
        # Massive va atrasado (plan sin tiempo real, o mercado cerrado): gana lo más reciente.
        try:
            fb = self.fallback.get_bars(self._fallback_symbol(ticker), interval, period)
        except Exception:  # noqa: BLE001
            return df
        if not len(fb):
            return df
        fb_ts = pd.to_datetime(fb["ts"])
        if daily:
            fb_newer = (fb_ts.dt.tz_localize(None) if fb_ts.dt.tz is not None else fb_ts).max().date() > newest.date()
        else:
            if fb_ts.dt.tz is None:
                fb_ts = fb_ts.dt.tz_localize(td.NY, ambiguous="NaT", nonexistent="shift_forward")
            fb_newer = fb_ts.max().timestamp() > newest.timestamp()
        if fb_newer:
            with self._lock:
                self._stale[ticker] = now
            log.warning("terminal massive %s: atrasado, se usa la fuente por defecto", ticker)
            return fb
        return df

    def get_quote(self, symbols: list[str]) -> dict[str, pd.DataFrame]:
        ours = [s for s in symbols if s.startswith(PREFIX)]
        rest = [s for s in symbols if not s.startswith(PREFIX)]
        out = self.fallback.get_quote(rest) if rest else {}
        from concurrent.futures import ThreadPoolExecutor

        def one(sym):
            try:
                df = self.get_bars(sym, td.QUOTE_INTERVAL, td.QUOTE_PERIOD).copy()
                ts = pd.to_datetime(df["ts"])
                if ts.dt.tz is None:
                    ts = ts.dt.tz_localize(td.NY, ambiguous="NaT", nonexistent="shift_forward")
                df["ts"] = ts.dt.tz_convert(QUOTE_TZ)
                return sym, df
            except Exception:  # noqa: BLE001
                return sym, None

        if ours:
            with ThreadPoolExecutor(max_workers=min(8, len(ours))) as ex:
                out.update({s: df for s, df in ex.map(one, ours) if df is not None and len(df)})
        return out


td.register_provider("massive", MassiveProvider)
