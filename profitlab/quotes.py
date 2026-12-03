"""Cotizaciones para la watchlist del Terminal (Entregable 5).

Para cada símbolo del universo se cotiza el instrumento que VE el trader:
  · CFD, futuros e índices con referencia (instruments.REF): esa referencia
    (US30 → ^DJI, ES → ES=F, XAUUSD → GC=F…), etiquetada.
  · Índices sin referencia: el índice en Yahoo (^VIX, ^OEX…).
  · Acciones y ETF: el propio símbolo (BRK.B → BRK-B en Yahoo).
Último precio y cierre anterior salen de las velas DIARIAS de Yahoo (la vela de
hoy se actualiza durante la sesión, con el retraso de Yahoo). Nada se estima:
si falta el dato, el símbolo vuelve con `error`.
"""
from __future__ import annotations

import re
import time
from typing import Callable, Optional

import pandas as pd

from . import instruments

SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,11}$")
MAX_SYMBOLS = 40
TTL = 60.0
_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_MAX = 500


def yahoo_symbol(symbol: str) -> tuple[str, str]:
    """(símbolo en Yahoo, qué se está cotizando)."""
    inst = instruments.resolve(symbol)
    if inst.ref:
        return inst.ref, inst.ref_label
    if inst.kind == "index":
        return f"^{inst.symbol}", f"índice {inst.symbol}"
    return inst.symbol.replace(".", "-"), inst.symbol


def quote_from_closes(symbol: str, ysym: str, label: str, closes: Optional[pd.Series]) -> dict:
    base = {"symbol": symbol, "source_symbol": ysym, "label": label, "source": "Yahoo (retraso ~15 min)"}
    s = closes.dropna() if closes is not None else None
    if s is None or len(s) < 2:
        return {**base, "error": "sin datos suficientes"}
    last, prev = float(s.iloc[-1]), float(s.iloc[-2])
    if not (last > 0 and prev > 0):
        return {**base, "error": "precio no válido"}
    return {**base, "last": last, "prev_close": prev, "change": last - prev,
            "change_pct": (last / prev - 1) * 100, "date": pd.Timestamp(s.index[-1]).strftime("%Y-%m-%d")}


def _download_daily(ysyms: list[str]) -> dict[str, pd.Series]:
    import yfinance as yf
    df = yf.download(" ".join(ysyms), period="5d", interval="1d", group_by="ticker",
                     auto_adjust=False, progress=False, threads=True)
    out: dict[str, pd.Series] = {}
    for y in ysyms:
        try:
            out[y] = (df["Close"] if len(ysyms) == 1 else df[y]["Close"]).dropna()
        except (KeyError, TypeError):
            continue
    return out


def get_quotes(symbols: list[str], download: Optional[Callable[[list[str]], dict[str, pd.Series]]] = None,
               now: Optional[float] = None) -> list[dict]:
    """Cotiza `symbols` (ya validados), con caché por símbolo de TTL segundos y una sola descarga por lote."""
    now = time.time() if now is None else now
    download = download or _download_daily
    out: dict[str, dict] = {}
    missing: dict[str, tuple[str, str]] = {}
    for s in symbols:
        hit = _CACHE.get(s)
        if hit and now - hit[0] < TTL:
            out[s] = hit[1]
        else:
            missing[s] = yahoo_symbol(s)
    if missing:
        try:
            series = download(sorted({y for y, _ in missing.values()}))
            err = None
        except Exception as e:  # noqa: BLE001 — el proveedor cae: cada símbolo lo dice
            series, err = {}, f"proveedor no disponible ({type(e).__name__})"
        for s, (y, label) in missing.items():
            q = quote_from_closes(s, y, label, series.get(y))
            if err and "error" in q:
                q["error"] = err
            out[s] = q
            if "error" not in q:
                _CACHE[s] = (now, q)
        if len(_CACHE) > _CACHE_MAX:
            for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[: len(_CACHE) - _CACHE_MAX]:
                _CACHE.pop(k, None)
    return [out[s] for s in symbols]


def parse_symbols(raw: str) -> list[str]:
    """'qqq, US30,spy,qqq' → ['QQQ', 'US30', 'SPY']. ValueError si algo no es un símbolo."""
    seen: list[str] = []
    for part in (raw or "").split(","):
        s = part.strip().upper()
        if not s:
            continue
        if not SYMBOL_RE.match(s):
            raise ValueError(f"Símbolo no válido: {s[:16]!r}")
        if s not in seen:
            seen.append(s)
    if not seen:
        raise ValueError("Indica al menos un símbolo")
    if len(seen) > MAX_SYMBOLS:
        raise ValueError(f"Máximo {MAX_SYMBOLS} símbolos por petición")
    return seen
