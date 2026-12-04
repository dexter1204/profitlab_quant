"""Datos del Trading Terminal (gratuito para usuarios registrados).

Cuatro piezas, sin red en las funciones puras (se prueban con un proveedor falso):

  · CATÁLOGO curado: símbolo ProfitLab (XAUUSD, NAS100, AAPL…) → nombre, clase,
    decimales, volumen, sesión y el símbolo de la fuente. El símbolo de la fuente
    NUNCA sale del API (marca blanca). Además se admite cualquier ticker simple
    de acción/ETF de EE. UU. que no esté en el catálogo si la fuente lo sirve.
  · PROVEEDOR enchufable (MarketDataProvider). `DefaultProvider` reutiliza los
    cargadores que ya usa api/main.py (librería → endpoint directo → proveedor
    configurado). TERMINAL_PROVIDER elige cuál: 'default', 'oanda' (CFD/forex, terminal_oanda.py)
    o 'massive' (metales y forex, terminal_massive.py); el resto sigue en la de defecto.
  · TEMPORALIDADES: intervalo base y profundidad por TimeframeKey, con
    agregación EN EL SERVIDOR para 2m, 3m, 10m, 2h, 4h, 1W y 1M.
  · CACHÉ por serie base con descarga única (single-flight): 4 gráficos pidiendo
    lo mismo provocan UNA descarga. Historial profundo + refresco de la cola.

Convención de tiempo (igual que src/lib/chartEngine.ts y src/lib/terminal/types.ts):
segundos de la HORA DE PARED del reloj del mercado, interpretada como UTC.
  · Instrumentos de EE. UU., forex, cripto, futuros y materias primas → hora de
    Nueva York (forex y cripto también, por coherencia entre gráficos).
  · Índices de otras bolsas (DAX, FTSE, Nikkei…) → hora de su bolsa.
  · Velas diarias → la fecha de la sesión a las 00:00; semanales → lunes 00:00;
    mensuales → día 1 a las 00:00.

Cómo añadir un proveedor con licencia
-------------------------------------
1. Implementa una clase con la interfaz `MarketDataProvider`:
     name: str
     symbol_for(inst) -> str                    símbolo en SU simbología
     get_bars(symbol, interval, period) -> DataFrame [ts, open, high, low, close, volume]
         ts con zona horaria (naive = hora de Nueva York); interval ∈ BASE_INTERVALS;
         period como '7d', '60d', '730d', 'max'. Lanza excepción si no hay datos.
     get_quote(symbols: list[str]) -> dict[symbol, DataFrame intradía reciente]
         (mismas columnas que get_bars, ≥ 2 sesiones; ts con la zona de la bolsa)
2. Regístrala: `register_provider("mi_proveedor", MiProveedor)`.
3. Selecciónala con TERMINAL_PROVIDER=mi_proveedor (variable de entorno).
Ningún texto del proveedor llega al cliente: los errores salen genéricos.
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

import numpy as np
import pandas as pd

log = logging.getLogger("profitlab.terminal")

NY = "America/New_York"
EPOCH = pd.Timestamp("1970-01-01")


# ════════════════════════════════════════════════════════════════════════════
# Catálogo
# ════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class Inst:
    symbol: str
    name: str
    cls: str                    # AssetClass de types.ts
    decimals: int
    has_volume: bool
    session: str                # '24x5' | '24x7' | 'rth'
    provider_symbol: str        # símbolo en la fuente por defecto (privado)
    tz: str = NY                # reloj en el que se pintan las velas
    aliases: tuple = ()
    dynamic: bool = False       # ticker simple fuera del catálogo

    def public(self) -> dict:
        """Instrument de types.ts (sin símbolo de la fuente)."""
        return {"symbol": self.symbol, "name": self.name, "cls": self.cls,
                "decimals": self.decimals, "hasVolume": self.has_volume, "session": self.session}


def _fx(sym, name, dec=5, aliases=()):
    return Inst(sym, name, "forex", dec, False, "24x5", f"{sym}=X", aliases=aliases)


def _fut(sym, name, psym, cls, dec, vol=True, session="24x5", aliases=()):
    return Inst(sym, name, cls, dec, vol, session, psym, aliases=aliases)


def _idx(sym, name, psym, tz=NY, dec=2, aliases=()):
    return Inst(sym, name, "indices", dec, False, "rth", psym, tz=tz, aliases=aliases)


def _cr(sym, name, dec=2):
    return Inst(f"{sym}USD", name, "cripto", dec, True, "24x7", f"{sym}-USD", aliases=(sym,))


def _st(sym, name, cls="acciones", dec=2, aliases=()):
    return Inst(sym, name, cls, dec, True, "rth", sym.replace(".", "-"), aliases=aliases)


_CATALOG_LIST: list[Inst] = [
    # ── Forex (volumen no real) ─────────────────────────────────────────────
    _fx("EURUSD", "Euro / Dólar"), _fx("GBPUSD", "Libra / Dólar"),
    _fx("USDJPY", "Dólar / Yen", 3), _fx("USDCHF", "Dólar / Franco suizo"),
    _fx("AUDUSD", "Dólar australiano / Dólar"), _fx("NZDUSD", "Dólar neozelandés / Dólar"),
    _fx("USDCAD", "Dólar / Dólar canadiense"), _fx("EURGBP", "Euro / Libra"),
    _fx("EURJPY", "Euro / Yen", 3), _fx("GBPJPY", "Libra / Yen", 3),
    _fx("USDMXN", "Dólar / Peso mexicano", 4), _fx("EURCHF", "Euro / Franco suizo"),
    _fx("AUDJPY", "Dólar australiano / Yen", 3), _fx("EURAUD", "Euro / Dólar australiano"),
    _fx("USDZAR", "Dólar / Rand sudafricano", 4),
    # ── Metales (precio real: futuro del mes) ───────────────────────────────
    _fut("XAUUSD", "Oro", "GC=F", "metales", 2, aliases=("GOLD", "ORO")),
    _fut("XAGUSD", "Plata", "SI=F", "metales", 3, aliases=("SILVER", "PLATA")),
    _fut("XPTUSD", "Platino", "PL=F", "metales", 2, aliases=("PLATINUM", "PLATINO")),
    _fut("XPDUSD", "Paladio", "PA=F", "metales", 2, aliases=("PALLADIUM", "PALADIO")),
    _fut("COPPER", "Cobre", "HG=F", "metales", 4, aliases=("COBRE", "XCUUSD")),
    # ── Índices al contado ──────────────────────────────────────────────────
    _idx("NAS100", "Nasdaq 100", "^NDX", aliases=("US100", "NDX", "USTEC")),
    _idx("US30", "Dow Jones 30", "^DJI", aliases=("DJI", "DOW", "DJ30")),
    _idx("SPX500", "S&P 500", "^GSPC", aliases=("US500", "SPX", "SP500")),
    _idx("US2000", "Russell 2000", "^RUT", aliases=("RUT", "RUSSELL")),
    _idx("GER40", "DAX 40 (Alemania)", "^GDAXI", tz="Europe/Berlin", aliases=("DAX", "DE40")),
    _idx("UK100", "FTSE 100 (Reino Unido)", "^FTSE", tz="Europe/London", aliases=("FTSE",)),
    _idx("JP225", "Nikkei 225 (Japón)", "^N225", tz="Asia/Tokyo", aliases=("NIKKEI", "N225")),
    _idx("FRA40", "CAC 40 (Francia)", "^FCHI", tz="Europe/Paris", aliases=("CAC", "CAC40")),
    _idx("EU50", "Euro Stoxx 50", "^STOXX50E", tz="Europe/Berlin", aliases=("STOXX50", "SX5E")),
    _idx("HK50", "Hang Seng (Hong Kong)", "^HSI", tz="Asia/Hong_Kong", aliases=("HSI", "HANGSENG")),
    _idx("ESP35", "IBEX 35 (España)", "^IBEX", tz="Europe/Madrid", aliases=("IBEX", "IBEX35")),
    _idx("AUS200", "S&P/ASX 200 (Australia)", "^AXJO", tz="Australia/Sydney", aliases=("ASX200",)),
    _idx("VIX", "VIX (volatilidad del S&P 500)", "^VIX"),
    # ── Materias primas (futuro del mes) ────────────────────────────────────
    _fut("WTI", "Petróleo WTI", "CL=F", "commodities", 2, aliases=("USOIL", "OIL", "PETROLEO")),
    _fut("BRENT", "Petróleo Brent", "BZ=F", "commodities", 2, aliases=("UKOIL",)),
    _fut("NATGAS", "Gas natural", "NG=F", "commodities", 3, aliases=("NGAS", "GAS")),
    _fut("GASOLINE", "Gasolina RBOB", "RB=F", "commodities", 4, aliases=("RBOB", "GASOLINA")),
    _fut("HEATOIL", "Gasóleo de calefacción", "HO=F", "commodities", 4, aliases=("HEATINGOIL",)),
    _fut("CORN", "Maíz", "ZC=F", "commodities", 2, aliases=("MAIZ",)),
    _fut("WHEAT", "Trigo", "ZW=F", "commodities", 2, aliases=("TRIGO",)),
    _fut("SOYBEAN", "Soja", "ZS=F", "commodities", 2, aliases=("SOJA", "SOYBEANS")),
    # Café, azúcar y cacao: la fuente no publica su volumen intradía → sin volumen.
    _fut("COFFEE", "Café", "KC=F", "commodities", 2, vol=False, session="rth", aliases=("CAFE",)),
    _fut("SUGAR", "Azúcar", "SB=F", "commodities", 2, vol=False, session="rth", aliases=("AZUCAR",)),
    _fut("COCOA", "Cacao", "CC=F", "commodities", 0, vol=False, session="rth", aliases=("CACAO",)),
    _fut("COTTON", "Algodón", "CT=F", "commodities", 2, session="rth", aliases=("ALGODON",)),
    # ── Cripto ─────────────────────────────────────────────────────────────
    _cr("BTC", "Bitcoin"), _cr("ETH", "Ethereum"), _cr("SOL", "Solana"),
    _cr("XRP", "XRP", 4), _cr("ADA", "Cardano", 4), _cr("DOGE", "Dogecoin", 5),
    _cr("LTC", "Litecoin"), _cr("BNB", "BNB"), _cr("AVAX", "Avalanche", 3),
    _cr("DOT", "Polkadot", 4), _cr("LINK", "Chainlink", 3),
    # ── Acciones de EE. UU. ─────────────────────────────────────────────────
    _st("AAPL", "Apple"), _st("MSFT", "Microsoft"), _st("NVDA", "NVIDIA"),
    _st("AMZN", "Amazon"), _st("META", "Meta Platforms"), _st("GOOGL", "Alphabet (Google)"),
    _st("TSLA", "Tesla"), _st("AMD", "AMD"), _st("NFLX", "Netflix"),
    _st("JPM", "JPMorgan Chase"), _st("AVGO", "Broadcom"), _st("BRK.B", "Berkshire Hathaway B", aliases=("BRKB", "BRK-B")),
    _st("V", "Visa"), _st("MA", "Mastercard"), _st("UNH", "UnitedHealth"),
    _st("XOM", "Exxon Mobil"), _st("LLY", "Eli Lilly"), _st("JNJ", "Johnson & Johnson"),
    _st("WMT", "Walmart"), _st("PG", "Procter & Gamble"), _st("COST", "Costco"),
    _st("HD", "Home Depot"), _st("BAC", "Bank of America"), _st("KO", "Coca-Cola"),
    _st("PEP", "PepsiCo"), _st("DIS", "Disney"), _st("INTC", "Intel"),
    _st("ORCL", "Oracle"), _st("CRM", "Salesforce"), _st("ADBE", "Adobe"),
    _st("PLTR", "Palantir"), _st("UBER", "Uber"), _st("COIN", "Coinbase"),
    _st("MSTR", "Strategy (MicroStrategy)"), _st("BA", "Boeing"), _st("NKE", "Nike"),
    _st("PYPL", "PayPal"), _st("QCOM", "Qualcomm"), _st("MU", "Micron"),
    # ── ETF ────────────────────────────────────────────────────────────────
    _st("SPY", "SPDR S&P 500 ETF", "etf"), _st("QQQ", "Invesco QQQ (Nasdaq 100)", "etf"),
    _st("IWM", "iShares Russell 2000", "etf"), _st("DIA", "SPDR Dow Jones", "etf"),
    _st("VOO", "Vanguard S&P 500", "etf"), _st("VTI", "Vanguard Total Stock Market", "etf"),
    _st("GLD", "SPDR Gold Shares", "etf"), _st("SLV", "iShares Silver Trust", "etf"),
    _st("USO", "United States Oil Fund", "etf"), _st("UNG", "United States Natural Gas Fund", "etf"),
    _st("TLT", "iShares 20+ Year Treasury", "etf"), _st("HYG", "iShares High Yield Corporate", "etf"),
    _st("XLF", "Financial Select Sector SPDR", "etf"), _st("XLE", "Energy Select Sector SPDR", "etf"),
    _st("XLK", "Technology Select Sector SPDR", "etf"), _st("SMH", "VanEck Semiconductor", "etf"),
    _st("ARKK", "ARK Innovation", "etf"), _st("EEM", "iShares MSCI Emerging Markets", "etf"),
    _st("GDX", "VanEck Gold Miners", "etf"), _st("IBIT", "iShares Bitcoin Trust", "etf"),
    _st("TQQQ", "ProShares UltraPro QQQ", "etf"), _st("SQQQ", "ProShares UltraPro Short QQQ", "etf"),
    # ── Futuros (contrato del mes) ──────────────────────────────────────────
    _fut("ES", "E-mini S&P 500 (mes actual)", "ES=F", "futuros", 2, aliases=("MES",)),
    _fut("NQ", "E-mini Nasdaq 100 (mes actual)", "NQ=F", "futuros", 2, aliases=("MNQ",)),
    _fut("YM", "E-mini Dow (mes actual)", "YM=F", "futuros", 0, aliases=("MYM",)),
    _fut("RTY", "E-mini Russell 2000 (mes actual)", "RTY=F", "futuros", 2, aliases=("M2K",)),
    _fut("GC", "Oro COMEX (mes actual)", "GC=F", "futuros", 1, aliases=("MGC",)),
    _fut("SI", "Plata COMEX (mes actual)", "SI=F", "futuros", 3),
    _fut("CL", "Crudo WTI NYMEX (mes actual)", "CL=F", "futuros", 2, aliases=("MCL",)),
    _fut("NG", "Gas natural NYMEX (mes actual)", "NG=F", "futuros", 3),
    _fut("ZN", "Nota del Tesoro 10 años (mes actual)", "ZN=F", "futuros", 3),
    _fut("ZB", "Bono del Tesoro 30 años (mes actual)", "ZB=F", "futuros", 3),
    _fut("6E", "Euro FX CME (mes actual)", "6E=F", "futuros", 5),
    # ── Bonos: rendimiento (%) de la deuda de EE. UU. ───────────────────────
    Inst("US13W", "Letra del Tesoro 13 semanas (rendimiento %)", "bonos", 3, False, "rth", "^IRX"),
    Inst("US5Y", "Bono EE. UU. 5 años (rendimiento %)", "bonos", 3, False, "rth", "^FVX"),
    Inst("US10Y", "Bono EE. UU. 10 años (rendimiento %)", "bonos", 3, False, "rth", "^TNX", aliases=("TNX",)),
    Inst("US30Y", "Bono EE. UU. 30 años (rendimiento %)", "bonos", 3, False, "rth", "^TYX"),
]

CATALOG: dict[str, Inst] = {i.symbol: i for i in _CATALOG_LIST}
ALIASES: dict[str, str] = {a: i.symbol for i in _CATALOG_LIST for a in i.aliases if a not in CATALOG}

CLASS_ORDER = ("forex", "metales", "indices", "commodities", "cripto", "acciones", "etf", "futuros", "bonos")
CLASS_LABEL = {"forex": "Forex", "metales": "Metales", "indices": "Índices", "commodities": "Materias primas",
               "cripto": "Cripto", "acciones": "Acciones", "etf": "ETF", "futuros": "Futuros", "bonos": "Bonos"}

# Ticker simple de acción/ETF de EE. UU. (AAPL, BRK.B, BF-B). Más estricto que
# hardening.TICKER_RE: sin '^' ni '=' (no se aceptan símbolos crudos de la fuente).
PLAIN_RE = re.compile(r"^[A-Z]{1,5}(?:[.-][A-Z]{1,2})?$")
US_TZ = {"America/New_York"}


class TerminalError(Exception):
    status = 502


class UnknownSymbol(TerminalError):
    status = 404


class NoData(TerminalError):
    status = 404


class Unavailable(TerminalError):
    status = 502


def _norm_text(s: str) -> str:
    """Mayúsculas y sin acentos (búsqueda insensible a tildes)."""
    s = unicodedata.normalize("NFKD", str(s or ""))
    return "".join(c for c in s if not unicodedata.combining(c)).upper().strip()


def resolve(symbol: str, allow_plain: bool = True) -> Inst:
    """Símbolo ProfitLab o alias → Inst. Un ticker simple fuera del catálogo se
    acepta como acción (se valida contra la fuente al pedir datos)."""
    s = _norm_text(symbol)
    if s in CATALOG:
        return CATALOG[s]
    if s in ALIASES:
        return CATALOG[ALIASES[s]]
    if allow_plain and PLAIN_RE.match(s):
        try:
            from api.hardening import TICKER_RE  # misma validación que el resto del API
        except ImportError:  # pragma: no cover — uso de la librería sin el API
            TICKER_RE = re.compile(r"^[A-Z0-9.^=_-]{1,16}$")
        if TICKER_RE.match(s):
            return Inst(s, s, "acciones", 2, True, "rth", s.replace(".", "-"), dynamic=True)
    raise UnknownSymbol(f"Símbolo no reconocido: {s[:16]}")


def catalog_grouped() -> list[dict]:
    out = []
    for c in CLASS_ORDER:
        items = [i.public() for i in _CATALOG_LIST if i.cls == c]
        if items:
            out.append({"cls": c, "label": CLASS_LABEL[c], "instruments": items})
    return out


# ════════════════════════════════════════════════════════════════════════════
# Temporalidades
# ════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True)
class TF:
    key: str
    base: str            # intervalo base de la fuente
    deep: str            # periodo del historial profundo
    tail: str            # periodo del refresco de cola
    agg: object = None   # minutos (int), 'W', 'M' o None
    ttl: float = 60.0    # refresco de la cola (s)

    @property
    def intraday(self) -> bool:
        return self.base != "1d"


# Límites de la fuente gratuita: 1m ≈ 7 días; 2–30m ≈ 60 días; 60m ≈ 730 días;
# diario sin límite. Las bases se comparten (1m/2m/3m, 5m/10m, 1h/2h/4h,
# 1D/1W/1M) → una sola descarga por instrumento para toda la familia.
TIMEFRAMES: dict[str, TF] = {
    "1m": TF("1m", "1m", "7d", "2d", None, 20.0),
    "2m": TF("2m", "1m", "7d", "2d", 2, 20.0),
    "3m": TF("3m", "1m", "7d", "2d", 3, 20.0),
    "5m": TF("5m", "5m", "60d", "5d", None, 60.0),
    "10m": TF("10m", "5m", "60d", "5d", 10, 60.0),
    "15m": TF("15m", "15m", "60d", "5d", None, 60.0),
    "30m": TF("30m", "30m", "60d", "5d", None, 60.0),
    "1h": TF("1h", "60m", "730d", "5d", None, 60.0),
    "2h": TF("2h", "60m", "730d", "5d", 120, 60.0),
    "4h": TF("4h", "60m", "730d", "5d", 240, 60.0),
    "1D": TF("1D", "1d", "max", "1mo", None, 600.0),
    "1W": TF("1W", "1d", "max", "1mo", "W", 600.0),
    "1M": TF("1M", "1d", "max", "1mo", "M", 600.0),
}
BASE_INTERVALS = ("1m", "5m", "15m", "30m", "60m", "1d")
_BASE_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1d": 86400}
# Cada cuánto se rehace el historial profundo (la cola se refresca con tf.ttl).
DEEP_TTL_INTRADAY = float(os.environ.get("TERMINAL_DEEP_TTL", "1800"))
DEEP_TTL_DAILY = float(os.environ.get("TERMINAL_DEEP_TTL_DAILY", "21600"))
ERROR_BACKOFF = 15.0


def max_bars() -> int:
    try:
        return max(100, int(os.environ.get("TERMINAL_MAX_BARS", "5000")))
    except ValueError:
        return 5000


def parse_tf(tf: str) -> TF:
    t = TIMEFRAMES.get(str(tf or "").strip())
    if t is None:
        raise ValueError(f"Temporalidad no válida. Usa una de: {', '.join(TIMEFRAMES)}")
    return t


# ════════════════════════════════════════════════════════════════════════════
# Normalización y agregación (puras)
# ════════════════════════════════════════════════════════════════════════════
COLS = ["time", "open", "high", "low", "close", "volume"]


def to_wall(raw: pd.DataFrame, tz: str, daily: bool, has_volume: bool, step_s: int | None = None) -> pd.DataFrame:
    """Velas de un proveedor → DataFrame [time (s de pared), open, high, low,
    close, volume]: sin precios nulos/no finitos, high/low coherentes con
    open/close, ordenadas y sin tiempos repetidos (gana la última)."""
    if raw is None or not len(raw):
        return pd.DataFrame(columns=COLS)
    df = raw.copy()
    ts = pd.to_datetime(df["ts"])
    if daily:
        # Fecha de la sesión en el reloj de la PROPIA fuente (no se convierte:
        # la medianoche de Londres pasada a NY sería «ayer»).
        wall = (ts.dt.tz_localize(None) if ts.dt.tz is not None else ts).dt.normalize()
    else:
        if ts.dt.tz is None:
            ts = ts.dt.tz_localize(NY, ambiguous="NaT", nonexistent="shift_forward")
        wall = ts.dt.tz_convert(tz).dt.tz_localize(None)
    out = pd.DataFrame({
        "time": ((wall - EPOCH) // pd.Timedelta(seconds=1)),
        "open": pd.to_numeric(df["open"], errors="coerce").to_numpy(dtype=float),
        "high": pd.to_numeric(df["high"], errors="coerce").to_numpy(dtype=float),
        "low": pd.to_numeric(df["low"], errors="coerce").to_numpy(dtype=float),
        "close": pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float),
        "volume": (pd.to_numeric(df["volume"], errors="coerce").to_numpy(dtype=float)
                   if "volume" in df else np.zeros(len(df))),
    })
    px = out[["open", "high", "low", "close"]].to_numpy(dtype=float)
    # Sin precio válido o anterior a 1970 (los gráficos no admiten tiempos negativos).
    ok = np.isfinite(px).all(axis=1) & (pd.to_numeric(out["time"], errors="coerce").fillna(-1) >= 0).to_numpy()
    out = out[ok].copy()
    if not len(out):
        return pd.DataFrame(columns=COLS)
    out["time"] = out["time"].astype("int64")
    out["high"] = out[["high", "open", "close"]].max(axis=1)
    out["low"] = out[["low", "open", "close"]].min(axis=1)
    vol = out["volume"].to_numpy(dtype=float)
    out["volume"] = np.where(np.isfinite(vol) & (vol > 0), vol, 0.0) if has_volume else 0.0
    out = out.sort_values("time", kind="stable")
    if step_s and len(out) >= 2:
        out = _snap_last(out, step_s)
    out = out.drop_duplicates(subset="time", keep="last").reset_index(drop=True)
    return out[COLS]


def _snap_last(df: pd.DataFrame, step_s: int) -> pd.DataFrame:
    """La fuente a veces añade un punto «en vivo» con la hora exacta del último
    precio (10:31:27). Se encaja en la rejilla de la vela anterior; si cae en
    la misma vela, solo actualiza su cierre y extremos."""
    t = df["time"].to_numpy()
    last, prev = int(t[-1]), int(t[-2])
    gap = last - prev
    if gap % step_s == 0:
        return df
    snapped = prev + (gap // step_s) * step_s
    df = df.copy()
    if snapped == prev:
        i_prev, i_last = df.index[-2], df.index[-1]
        df.loc[i_prev, "close"] = df.loc[i_last, "close"]
        df.loc[i_prev, "high"] = max(df.loc[i_prev, "high"], df.loc[i_last, "high"])
        df.loc[i_prev, "low"] = min(df.loc[i_prev, "low"], df.loc[i_last, "low"])
        return df.iloc[:-1]
    df.loc[df.index[-1], "time"] = snapped
    return df


def _ohlc(df: pd.DataFrame, keys, times) -> pd.DataFrame:
    g = df.assign(_k=keys, _t=times).groupby("_k", sort=True)
    out = pd.DataFrame({
        "time": g["_t"].first(), "open": g["open"].first(), "high": g["high"].max(),
        "low": g["low"].min(), "close": g["close"].last(), "volume": g["volume"].sum(),
    })
    return out.sort_values("time").reset_index(drop=True)[COLS]


def session_anchor(df: pd.DataFrame) -> int:
    """Minuto de apertura de la sesión (en el reloj de las velas): la hora más
    frecuente de la PRIMERA vela de cada día (09:30 en EE. UU., 09:00 el DAX…).
    Un día al que le falte la primera vela no lo desplaza."""
    if not len(df):
        return 0
    t = df["time"].to_numpy(dtype="int64")
    day = t // 86400
    first = pd.Series(t).groupby(day).min().to_numpy()
    mins = (first - (first // 86400) * 86400) // 60
    vals, counts = np.unique(mins, return_counts=True)
    return int(vals[np.argmax(counts)])


def aggregate_minutes(df: pd.DataFrame, minutes: int, anchor_min: int = 0) -> pd.DataFrame:
    """Agrega a `minutes` minutos con tramos anclados a `anchor_min` dentro de
    cada día (un tramo nunca mezcla dos días). Hora = inicio del tramo."""
    if not len(df) or minutes <= 1:
        return df.copy()
    t = df["time"].to_numpy(dtype="int64")
    day = t // 86400
    mod = (t - day * 86400) // 60
    bucket = np.floor_divide(mod - anchor_min, minutes)
    start = day * 86400 + (anchor_min + bucket * minutes) * 60
    keys = day * 100000 + (bucket + 50000)          # (día, tramo) → entero único
    return _ohlc(df, keys, start)


def aggregate_weekly(df: pd.DataFrame) -> pd.DataFrame:
    """Diario → semanal (lunes a domingo; hora = lunes 00:00)."""
    if not len(df):
        return df.copy()
    day = df["time"].to_numpy(dtype="int64") // 86400
    monday = day - ((day + 3) % 7)                  # el día 0 (1970-01-01) fue jueves
    return _ohlc(df, monday, monday * 86400)


def aggregate_monthly(df: pd.DataFrame) -> pd.DataFrame:
    """Diario → mensual por mes natural (hora = día 1 a las 00:00)."""
    if not len(df):
        return df.copy()
    months = pd.to_datetime(df["time"].to_numpy(dtype="int64"), unit="s").to_numpy().astype("datetime64[M]")
    key = months.astype("int64")
    start = months.astype("datetime64[s]").astype("int64")
    return _ohlc(df, key, start)


def apply_tf(base: pd.DataFrame, tf: TF, inst: Inst) -> pd.DataFrame:
    if tf.agg is None:
        return base
    if tf.agg == "W":
        return aggregate_weekly(base)
    if tf.agg == "M":
        return aggregate_monthly(base)
    anchor = session_anchor(base) if inst.session == "rth" else 0
    return aggregate_minutes(base, int(tf.agg), anchor)


def bars_payload(df: pd.DataFrame) -> list[dict]:
    """DataFrame → lista de Bar (types.ts) con números JSON válidos."""
    rows = []
    for t, o, h, lo, c, v in df[COLS].itertuples(index=False, name=None):
        rows.append({"time": int(t), "open": float(o), "high": float(h), "low": float(lo),
                     "close": float(c), "volume": float(v) if math.isfinite(v) else 0.0})
    return rows


# ════════════════════════════════════════════════════════════════════════════
# Proveedores
# ════════════════════════════════════════════════════════════════════════════
class MarketDataProvider(Protocol):
    name: str

    def symbol_for(self, inst: Inst) -> str: ...

    def get_bars(self, symbol: str, interval: str, period: str) -> pd.DataFrame: ...

    def get_quote(self, symbols: list[str]) -> dict[str, pd.DataFrame]: ...


class DefaultProvider:
    """Fuente gratuita actual. Reutiliza los cargadores del motor en el mismo
    orden que api/main.py: librería → endpoint directo → proveedor configurado
    (este último solo para acciones simples e intradía, que es lo que sirve)."""

    name = "default"

    def symbol_for(self, inst: Inst) -> str:
        return inst.provider_symbol

    def _loaders(self, symbol: str, interval: str, period: str):
        from profitlab.data import yahoo_direct as _yd
        from profitlab.data import yfinance as _yf
        loaders = [lambda: _yf.intraday_bars(symbol, interval=interval, period=period, keep_tz=True),
                   lambda: _yd.intraday_bars(symbol, interval=interval, period=period, keep_tz=True)]
        from profitlab import data as pdata
        plain = PLAIN_RE.match(symbol.replace("-", ".")) is not None
        if plain and interval != "1d" and pdata.vendor_name() not in ("yf", "yfinance", "demo", "mock", "offline"):
            # Devuelve hora de NY sin zona: to_wall la interpreta así.
            loaders.append(lambda: pdata.intraday_bars(symbol, interval=interval, period=period))
        return loaders

    def get_bars(self, symbol: str, interval: str, period: str) -> pd.DataFrame:
        last: Exception | None = None
        for load in self._loaders(symbol, interval, period):
            try:
                df = load()
                if df is not None and len(df):
                    return df
            except Exception as e:  # noqa: BLE001 — se prueba la siguiente fuente
                last = e
        raise RuntimeError(f"sin velas ({type(last).__name__ if last else 'vacío'})")

    def get_quote(self, symbols: list[str]) -> dict[str, pd.DataFrame]:
        """Velas de 15m de los últimos 5 días, en paralelo (acotado). Se usa el
        intradía y no la vela diaria porque la diaria de la fuente llega tarde
        en futuros y cripto (p. ej. la del día aún no existe o va desfasada)."""
        from concurrent.futures import ThreadPoolExecutor

        def one(sym):
            try:
                return sym, self.get_bars(sym, QUOTE_INTERVAL, QUOTE_PERIOD)
            except Exception:  # noqa: BLE001 — sin dato: el símbolo se omite
                return sym, None

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(symbols)))) as ex:
            return {s: df for s, df in ex.map(one, symbols) if df is not None and len(df)}


_PROVIDERS: dict[str, Callable[[], MarketDataProvider]] = {"default": DefaultProvider}
_provider_lock = threading.Lock()
_provider_inst: dict[str, MarketDataProvider] = {}


def register_provider(name: str, factory: Callable[[], MarketDataProvider]) -> None:
    _PROVIDERS[name.lower()] = factory


def get_provider() -> MarketDataProvider:
    name = os.environ.get("TERMINAL_PROVIDER", "default").strip().lower() or "default"
    if name == "oanda" and "oanda" not in _PROVIDERS:
        from profitlab import terminal_oanda  # noqa: F401 — se registra al importarse
    if name == "massive" and "massive" not in _PROVIDERS:
        from profitlab import terminal_massive  # noqa: F401 — se registra al importarse
    with _provider_lock:
        if name not in _provider_inst:
            factory = _PROVIDERS.get(name)
            if factory is None:
                raise RuntimeError(f"TERMINAL_PROVIDER no válido: {name!r}")
            _provider_inst[name] = factory()
        return _provider_inst[name]


# ════════════════════════════════════════════════════════════════════════════
# Caché con descarga única (single-flight)
# ════════════════════════════════════════════════════════════════════════════
@dataclass
class _Series:
    lock: threading.Lock = field(default_factory=threading.Lock)
    df: Optional[pd.DataFrame] = None
    deep_at: float = 0.0
    tail_at: float = 0.0
    err_at: float = 0.0
    err_nodata: bool = False
    version: int = 0


_SERIES: "OrderedDict[tuple, _Series]" = OrderedDict()
_SERIES_LOCK = threading.Lock()
_OUT: dict[tuple, tuple] = {}
_PLAIN_BAD: dict[str, float] = {}       # tickers simples sin datos (caché negativa)
_PLAIN_OK: dict[str, float] = {}
PLAIN_BAD_TTL = 600.0
PLAIN_OK_TTL = 3600.0
_KEEP_ROWS = 40000                      # tope de filas por serie base (memoria)


def _cache_max() -> int:
    try:
        return int(os.environ.get("TERMINAL_CACHE_MAX", "400"))
    except ValueError:
        return 400


def clear_cache() -> None:
    with _SERIES_LOCK:
        _SERIES.clear()
        _OUT.clear()
        _PLAIN_BAD.clear()
        _PLAIN_OK.clear()
        _QUOTES.clear()


def _entry(key: tuple) -> _Series:
    with _SERIES_LOCK:
        e = _SERIES.get(key)
        if e is None:
            e = _SERIES[key] = _Series()
        _SERIES.move_to_end(key)
        while len(_SERIES) > _cache_max():
            old, _ = _SERIES.popitem(last=False)
            for k in [k for k in _OUT if k[2] == old]:
                _OUT.pop(k, None)
        return e


def _fetch_wall(provider: MarketDataProvider, inst: Inst, interval: str, period: str) -> pd.DataFrame:
    raw = provider.get_bars(provider.symbol_for(inst), interval, period)
    if raw is None or not len(raw):
        raise NoData("vacío")
    if inst.dynamic:
        # Ticker libre: solo acciones/ETF de bolsas de EE. UU.
        tz = getattr(pd.to_datetime(raw["ts"]).dt, "tz", None)
        if tz is not None and str(tz) not in US_TZ:
            raise NoData("no es un valor de EE. UU.")
    return to_wall(raw, inst.tz, interval == "1d", inst.has_volume, _BASE_SECONDS.get(interval))


def _base(inst: Inst, tf: TF, now: float | None = None) -> tuple[pd.DataFrame, float, int, tuple]:
    """Serie base del instrumento para la familia de `tf` (descarga única)."""
    provider = get_provider()
    key = (provider.name, provider.symbol_for(inst), inst.tz, tf.base, tf.deep, inst.has_volume)
    e = _entry(key)
    with e.lock:
        now = time.time() if now is None else now
        deep_ttl = DEEP_TTL_INTRADAY if tf.intraday else DEEP_TTL_DAILY
        need_deep = e.df is None or now - e.deep_at >= deep_ttl
        need_tail = not need_deep and now - e.tail_at >= tf.ttl
        if (need_deep or need_tail) and now - e.err_at < ERROR_BACKOFF:
            # Falló hace muy poco: no se insiste (se sirve lo que haya).
            if e.df is None:
                raise NoData("vacío") if e.err_nodata else Unavailable("fuente no disponible")
        elif need_deep or need_tail:
            try:
                if need_deep:
                    df = _fetch_wall(provider, inst, tf.base, tf.deep)
                    if not len(df):
                        raise NoData("vacío")
                    e.df, e.deep_at, e.tail_at, e.version = df, now, now, e.version + 1
                else:
                    tail = _fetch_wall(provider, inst, tf.base, tf.tail)
                    if len(tail):
                        t0 = int(tail["time"].iloc[0])
                        head = e.df[e.df["time"] < t0]
                        if tf.intraday and len(head) and int(head["time"].iloc[-1]) < t0 - 4 * 86400:
                            # Hueco entre historial y cola (servidor dormido): historial nuevo.
                            e.deep_at = 0.0
                        merged = pd.concat([head, tail], ignore_index=True)
                        if len(merged) > _KEEP_ROWS:
                            merged = merged.iloc[-_KEEP_ROWS:].reset_index(drop=True)
                        e.df = merged
                        e.version += 1
                    e.tail_at = now
                e.err_at, e.err_nodata = 0.0, False
            except NoData:
                e.err_at, e.err_nodata = now, True
                if e.df is None:
                    raise
            except Exception as ex:  # noqa: BLE001 — el detalle no sale del servidor
                e.err_at, e.err_nodata = now, False
                log.warning("terminal %s %s: %s", inst.symbol, tf.base, type(ex).__name__)
                if e.df is None:
                    raise Unavailable("fuente no disponible") from None
        return e.df, e.tail_at, e.version, key


def get_bars(symbol: str, tf_key: str, force: bool = False, now: float | None = None) -> dict:
    """BarsResponse de types.ts: {symbol, tf, bars, asof, partial}."""
    tf = parse_tf(tf_key)
    inst = resolve(symbol)
    if inst.dynamic:
        bad = _PLAIN_BAD.get(inst.symbol)
        if bad and (time.time() - bad) < PLAIN_BAD_TTL:
            raise NoData(f"Sin datos para {inst.symbol}")
    if force:
        # Refresco pedido por el usuario: adelanta la cola (como mucho cada 5 s).
        psym, t_now = get_provider().symbol_for(inst), time.time()
        with _SERIES_LOCK:
            for k, e in _SERIES.items():
                if k[1] == psym and k[3] == tf.base and t_now - e.tail_at >= 5.0:
                    e.tail_at = 0.0
    try:
        base, asof, version, key = _base(inst, tf, now)
    except NoData:
        if inst.dynamic:
            _PLAIN_BAD[inst.symbol] = time.time()
        raise NoData(f"Sin datos para {inst.symbol} en {tf.key}") from None
    if inst.dynamic:
        _PLAIN_OK[inst.symbol] = time.time()
    okey = (inst.symbol, tf.key, key)
    hit = _OUT.get(okey)
    if hit and hit[0] == version:
        return hit[1]
    out = apply_tf(base, tf, inst)
    cap = max_bars()
    capped = len(out) > cap
    if capped:
        out = out.iloc[-cap:]
    resp = {"symbol": inst.symbol, "tf": tf.key, "bars": bars_payload(out),
            "asof": int(asof) if asof else None, "partial": bool(tf.intraday or capped)}
    _OUT[okey] = (version, resp)
    return resp


# ── Búsqueda ────────────────────────────────────────────────────────────────
def plain_ticker_exists(sym: str) -> bool:
    """¿La fuente sirve este ticker simple de EE. UU.? (caché positiva/negativa)."""
    now = time.time()
    if now - _PLAIN_OK.get(sym, 0) < PLAIN_OK_TTL:
        return True
    if now - _PLAIN_BAD.get(sym, 0) < PLAIN_BAD_TTL:
        return False
    try:
        inst = resolve(sym)
        if not inst.dynamic:
            return True
        df = _fetch_wall(get_provider(), inst, "1d", "5d")
        ok = len(df) > 0
    except Exception:  # noqa: BLE001
        ok = False
    (_PLAIN_OK if ok else _PLAIN_BAD)[sym] = now
    return ok


def search(q: str, cls: str | None = None, limit: int = 30, validate_plain: bool = True) -> list[dict]:
    qn = _norm_text(q)[:32]
    cls = (cls or "").strip().lower() or None
    if cls and cls not in CLASS_LABEL:
        raise ValueError("Clase no válida")
    scored: list[tuple[int, int, Inst]] = []
    for n, inst in enumerate(_CATALOG_LIST):
        if cls and inst.cls != cls:
            continue
        if not qn:
            scored.append((5, n, inst))
            continue
        name = _norm_text(inst.name)
        sym = inst.symbol
        if sym == qn or qn in inst.aliases:
            r = 0
        elif sym.startswith(qn):
            r = 1
        elif any(a.startswith(qn) for a in inst.aliases):
            r = 2
        elif any(w.startswith(qn) for w in re.split(r"[^A-Z0-9&]+", name) if w):
            r = 3
        elif qn in sym or qn in name:
            r = 4
        else:
            continue
        scored.append((r, n, inst))
    scored.sort(key=lambda x: (x[0], x[1]))
    out = [i.public() for _, _, i in scored[:limit]]
    exact = any(r == 0 for r, _, _ in scored)
    if (validate_plain and qn and not exact and cls in (None, "acciones") and PLAIN_RE.match(qn)
            and qn not in CATALOG and qn not in ALIASES):
        if plain_ticker_exists(qn):
            out.insert(0, resolve(qn).public())
            out = out[:limit]
    return out


# ── Cotizaciones ────────────────────────────────────────────────────────────
QUOTES_TTL = 30.0
MAX_QUOTES = 40
_QUOTES: dict[str, tuple[float, Optional[dict]]] = {}
_QUOTES_LOCK = threading.Lock()


def _f(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


QUOTE_INTERVAL = "15m"
QUOTE_PERIOD = "5d"


def quote_from_intraday(inst: Inst, raw: Optional[pd.DataFrame], asof: float) -> Optional[dict]:
    """Cotización a partir de velas INTRADÍA (las mismas que ve el gráfico).
    Día = fecha local de la bolsa de la fuente (cripto: UTC; forex: Londres).
      last = cierre de la vela más reciente · change = last − cierre del día
      anterior con datos · high/low/volume = del día de la última vela.
    Nada se estima: lo que no se puede calcular va como null y un símbolo sin
    último precio se omite (None)."""
    if raw is None or not len(raw):
        return None
    ts = pd.to_datetime(raw["ts"])
    if ts.dt.tz is not None:
        ts = ts.dt.tz_localize(None)              # hora local de la bolsa
    d = pd.DataFrame({"ts": ts.to_numpy(),
                      **{c: pd.to_numeric(raw[c], errors="coerce").to_numpy(dtype=float)
                         for c in ("open", "high", "low", "close")},
                      "volume": (pd.to_numeric(raw["volume"], errors="coerce").to_numpy(dtype=float)
                                 if "volume" in raw else np.nan)})
    d = d[np.isfinite(d[["open", "high", "low", "close"]].to_numpy(dtype=float)).all(axis=1)]
    if not len(d):
        return None
    d = d.drop_duplicates(subset="ts", keep="last").sort_values("ts")
    day = d["ts"].dt.normalize()
    today = d[day == day.iloc[-1]]
    before = d[day < day.iloc[-1]]
    last = float(today["close"].iloc[-1])
    prev = float(before["close"].iloc[-1]) if len(before) else None
    change = (last - prev) if prev is not None else None
    pct = (change / prev * 100.0) if (change is not None and prev) else None
    vol = None
    if inst.has_volume:
        v = today["volume"].to_numpy(dtype=float)
        v = v[np.isfinite(v)]
        vol = float(v.sum()) if len(v) and v.sum() > 0 else None
    return {"symbol": inst.symbol, "last": last, "change": change, "change_pct": pct,
            "high": float(today[["high", "open", "close"]].to_numpy().max()),
            "low": float(today[["low", "open", "close"]].to_numpy().min()),
            "volume": vol, "asof": int(asof)}


def parse_symbols(raw: str) -> list[str]:
    seen: list[str] = []
    for part in (raw or "").split(","):
        s = _norm_text(part)
        if not s:
            continue
        if not re.match(r"^[A-Z0-9.\-]{1,16}$", s):
            raise ValueError("Símbolo no válido")
        if s not in seen:
            seen.append(s)
    if not seen:
        raise ValueError("Indica al menos un símbolo")
    if len(seen) > MAX_QUOTES:
        raise ValueError(f"Máximo {MAX_QUOTES} símbolos por petición")
    return seen


def get_quotes(symbols: list[str], now: float | None = None) -> list[dict]:
    insts: list[Inst] = []
    for s in symbols:
        try:
            inst = resolve(s)
        except UnknownSymbol:
            continue
        if inst.dynamic and not plain_ticker_exists(inst.symbol):
            continue
        if inst.symbol not in [i.symbol for i in insts]:
            insts.append(inst)
    provider = get_provider()
    with _QUOTES_LOCK:   # un lote a la vez: el segundo reutiliza lo que bajó el primero
        now = time.time() if now is None else now
        missing = [i for i in insts if not (i.symbol in _QUOTES and now - _QUOTES[i.symbol][0] < QUOTES_TTL)]
        if missing:
            psyms = sorted({provider.symbol_for(i) for i in missing})
            try:
                daily = provider.get_quote(psyms)
            except Exception as e:  # noqa: BLE001
                log.warning("terminal quotes: %s", type(e).__name__)
                daily = {}
            for i in missing:
                q = quote_from_intraday(i, daily.get(provider.symbol_for(i)), now)
                _QUOTES[i.symbol] = (now if q else now - QUOTES_TTL + ERROR_BACKOFF, q)
        return [q for i in insts if (q := _QUOTES.get(i.symbol, (0, None))[1]) is not None]
