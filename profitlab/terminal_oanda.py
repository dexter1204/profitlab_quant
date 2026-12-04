"""Proveedor OANDA para el Trading Terminal (CFD y forex en tiempo real, ~24 h).

Se activa con variables de entorno (la clave nunca sale del servidor):
  TERMINAL_PROVIDER=oanda          usa OANDA para lo que cubre y la fuente por
                                   defecto para el resto (acciones, ETF, cripto…)
  OANDA_API_TOKEN=…                token personal de la cuenta (práctica o real)
  OANDA_ENV=practice | live        servidor de práctica (por defecto) o real

Velas: /v3/instruments/{instrumento}/candles, precio medio (M), incluida la vela
en curso. Diarias alineadas a las 17:00 de Nueva York (convención del forex):
la vela que abre el domingo a las 17:00 es la del lunes. El volumen de OANDA es
de ticks (no negociado); solo se muestra donde el catálogo admite volumen.

Si OANDA no tiene un instrumento en la cuenta, o falla, ese instrumento se pide a
la fuente por defecto (DefaultProvider) sin que el cliente note nada.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import pandas as pd
import requests

from profitlab import terminal_data as td

log = logging.getLogger("profitlab.terminal.oanda")

# Símbolo ProfitLab → instrumento OANDA v20.
OANDA_SYMBOLS: dict[str, str] = {
    "XAUUSD": "XAU_USD", "XAGUSD": "XAG_USD", "XPTUSD": "XPT_USD",
    "NAS100": "NAS100_USD", "US30": "US30_USD", "SPX500": "SPX500_USD", "US2000": "US2000_USD",
    "UK100": "UK100_GBP", "JP225": "JP225_USD",
    "WTI": "WTICO_USD", "BRENT": "BCO_USD", "NATGAS": "NATGAS_USD",
    "EURUSD": "EUR_USD", "GBPUSD": "GBP_USD", "USDJPY": "USD_JPY", "USDCHF": "USD_CHF",
    "AUDUSD": "AUD_USD", "NZDUSD": "NZD_USD", "USDCAD": "USD_CAD", "EURGBP": "EUR_GBP",
    "EURJPY": "EUR_JPY", "GBPJPY": "GBP_JPY", "USDMXN": "USD_MXN",
}
PREFIX = "oanda:"
GRANULARITY = {"1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30", "60m": "H1", "1d": "D"}
STEP_S = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1d": 86400}
MAX_COUNT = 5000          # tope de OANDA por petición
MAX_PAGES = 4             # historial profundo: hasta 20.000 velas base
UNSUPPORTED_TTL = 3600.0  # instrumento que la cuenta no tiene: se vuelve a probar en 1 h


def _period_seconds(period: str) -> Optional[int]:
    p = (period or "").strip().lower()
    if p == "max":
        return None
    try:
        if p.endswith("mo"):
            return int(p[:-2]) * 31 * 86400
        if p.endswith("d"):
            return int(p[:-1]) * 86400
        if p.endswith("y"):
            return int(p[:-1]) * 366 * 86400
    except ValueError:
        pass
    return None


def candles_to_frame(candles: list[dict], daily: bool) -> pd.DataFrame:
    """Respuesta de OANDA → DataFrame [ts, open, high, low, close, volume] (pura).
    Intradía: ts en UTC con zona. Diario: fecha de la sesión (17:00 NY → día
    siguiente) a las 00:00 en hora de Nueva York."""
    rows = []
    for c in candles or []:
        m = c.get("mid") or {}
        try:
            o, h, l, cl = (float(m["o"]), float(m["h"]), float(m["l"]), float(m["c"]))
        except (KeyError, TypeError, ValueError):
            continue
        rows.append((c.get("time"), o, h, l, cl, float(c.get("volume") or 0)))
    if not rows:
        return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    ts = pd.to_datetime(df["ts"], utc=True)
    if daily:
        # Apertura 17:00 NY → la sesión es la del día siguiente.
        ts = (ts.dt.tz_convert(td.NY) + pd.Timedelta(hours=7)).dt.normalize()
    df["ts"] = ts
    return df


class OandaClient:
    def __init__(self, token: str, env: str = "practice", session: Optional[requests.Session] = None):
        self.base = "https://api-fxtrade.oanda.com" if env == "live" else "https://api-fxpractice.oanda.com"
        self.s = session or requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept-Datetime-Format": "RFC3339"})

    def candles(self, instrument: str, granularity: str, count: int, to: Optional[str] = None) -> list[dict]:
        params = {"granularity": granularity, "price": "M", "count": str(max(1, min(MAX_COUNT, count)))}
        if granularity == "D":
            params.update({"dailyAlignment": "17", "alignmentTimezone": td.NY})
        if to:
            params["to"] = to
        r = self.s.get(f"{self.base}/v3/instruments/{instrument}/candles", params=params, timeout=12)
        if r.status_code in (400, 404):
            raise LookupError("instrumento no disponible")
        r.raise_for_status()
        return r.json().get("candles") or []


class OandaProvider:
    """OANDA para lo que cubre; la fuente por defecto para el resto."""

    name = "oanda"

    def __init__(self, client: Optional[OandaClient] = None, fallback=None):
        token = os.environ.get("OANDA_API_TOKEN", "").strip()
        self.client = client or (OandaClient(token, os.environ.get("OANDA_ENV", "practice").strip().lower()) if token else None)
        self.fallback = fallback or td.DefaultProvider()
        self._bad: dict[str, float] = {}
        self._lock = threading.Lock()

    def _usable(self, instrument: str) -> bool:
        with self._lock:
            t = self._bad.get(instrument)
            return not (t and time.time() - t < UNSUPPORTED_TTL)

    def symbol_for(self, inst: "td.Inst") -> str:
        o = OANDA_SYMBOLS.get(inst.symbol)
        if self.client and o and self._usable(o):
            return PREFIX + o
        return self.fallback.symbol_for(inst)

    def _fetch(self, instrument: str, interval: str, period: str) -> pd.DataFrame:
        gran = GRANULARITY.get(interval)
        if not gran:
            raise ValueError("intervalo no admitido")
        step = STEP_S[interval]
        span = _period_seconds(period)
        want = MAX_COUNT * MAX_PAGES if span is None else max(2, span // step)
        frames, to, got = [], None, 0
        for _ in range(MAX_PAGES):
            n = min(MAX_COUNT, want - got)
            if n <= 0:
                break
            cs = self.client.candles(instrument, gran, n, to)
            if not cs:
                break
            frames.append(cs)
            got += len(cs)
            if len(cs) < n:
                break
            first = cs[0].get("time")
            try:
                t0 = pd.Timestamp(first)
                to = (t0 - pd.Timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
            except Exception:  # noqa: BLE001
                break
        allc = [c for page in reversed(frames) for c in page]
        df = candles_to_frame(allc, interval == "1d")
        if not len(df):
            raise td.NoData("vacío")
        return df.drop_duplicates(subset="ts", keep="last").sort_values("ts").reset_index(drop=True)

    def get_bars(self, symbol: str, interval: str, period: str) -> pd.DataFrame:
        if not symbol.startswith(PREFIX):
            return self.fallback.get_bars(symbol, interval, period)
        instrument = symbol[len(PREFIX):]
        try:
            return self._fetch(instrument, interval, period)
        except LookupError:
            with self._lock:
                self._bad[instrument] = time.time()
            log.warning("terminal oanda: %s no disponible en la cuenta", instrument)
            # Esta misma petición pasa a la fuente por defecto.
            sym = next((k for k, v in OANDA_SYMBOLS.items() if v == instrument), None)
            if sym is None:
                raise
            return self.fallback.get_bars(self.fallback.symbol_for(td.resolve(sym, allow_plain=False)), interval, period)
        except Exception as e:  # noqa: BLE001 — el detalle no sale del servidor
            log.warning("terminal oanda %s %s: %s", instrument, interval, type(e).__name__)
            raise

    def get_quote(self, symbols: list[str]) -> dict[str, pd.DataFrame]:
        ours = [s for s in symbols if s.startswith(PREFIX)]
        rest = [s for s in symbols if not s.startswith(PREFIX)]
        out = self.fallback.get_quote(rest) if rest else {}
        from concurrent.futures import ThreadPoolExecutor

        def one(sym):
            try:
                df = self._fetch(sym[len(PREFIX):], td.QUOTE_INTERVAL, td.QUOTE_PERIOD)
                # Día de la cotización en hora de Nueva York.
                df = df.copy()
                df["ts"] = pd.to_datetime(df["ts"], utc=True).dt.tz_convert(td.NY)
                return sym, df
            except Exception:  # noqa: BLE001
                return sym, None

        if ours:
            with ThreadPoolExecutor(max_workers=min(8, len(ours))) as ex:
                out.update({s: df for s, df in ex.map(one, ours) if df is not None and len(df)})
        return out


td.register_provider("oanda", OandaProvider)
