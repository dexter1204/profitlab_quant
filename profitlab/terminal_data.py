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
    Se sirve SIEMPRE desde la caché (stale-while-revalidate): la petición no
    espera a la fuente salvo la primera descarga de la serie; el refresco va en
    segundo plano, con presupuesto de tiempo, y solo cambia la `version` si
    cambian las velas (respuestas incrementales `since`/`v`, ETag y 304).
    terminal_live.py mantiene al día las series activas y publica el stream.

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

import gzip
import itertools
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

import numpy as np
import pandas as pd

try:  # serialización más rápida si está instalado (opcional; si no, json compacto)
    import orjson as _orjson
except ImportError:  # pragma: no cover
    _orjson = None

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
        """Instrument de types.ts (sin símbolo de la fuente). `tz`: reloj de la
        bolsa en el que se pintan las velas (hora de pared → hora real)."""
        return {"symbol": self.symbol, "name": self.name, "cls": self.cls,
                "decimals": self.decimals, "hasVolume": self.has_volume, "session": self.session, "tz": self.tz}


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
    # Índice dólar (ICE): cotiza casi 24 h entre semana.
    Inst("DXY", "Índice dólar (DXY)", "indices", 3, False, "24x5", "DX-Y.NYB", aliases=("USDX", "DOLARINDEX")),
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
# Colas PEQUEÑAS (1m: la sesión en curso; intradía: 2 días; diario: 5 días): el
# refresco solo necesita cubrir lo ocurrido desde el anterior. Si la cola no
# solapa con lo que hay en caché (serie inactiva mucho tiempo, cambio de
# sesión), el siguiente refresco rehace el historial completo.
TIMEFRAMES: dict[str, TF] = {
    "1m": TF("1m", "1m", "7d", "1d", None, 20.0),
    "2m": TF("2m", "1m", "7d", "1d", 2, 20.0),
    "3m": TF("3m", "1m", "7d", "1d", 3, 20.0),
    "5m": TF("5m", "5m", "60d", "2d", None, 60.0),
    "10m": TF("10m", "5m", "60d", "2d", 10, 60.0),
    "15m": TF("15m", "15m", "60d", "2d", None, 60.0),
    "30m": TF("30m", "30m", "60d", "2d", None, 60.0),
    "1h": TF("1h", "60m", "730d", "2d", None, 60.0),
    "2h": TF("2h", "60m", "730d", "2d", 120, 60.0),
    "4h": TF("4h", "60m", "730d", "2d", 240, 60.0),
    "1D": TF("1D", "1d", "max", "5d", None, 600.0),
    "1W": TF("1W", "1d", "max", "5d", "W", 600.0),
    "1M": TF("1M", "1d", "max", "5d", "M", 600.0),
}
BASE_INTERVALS = ("1m", "5m", "15m", "30m", "60m", "1d")
_BASE_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1d": 86400}
# Cada cuánto se rehace el historial profundo (la cola se refresca con tf.ttl).
# Con colas que solapan, el historial no cambia: se rehace poco (3 h / 12 h).
DEEP_TTL_INTRADAY = float(os.environ.get("TERMINAL_DEEP_TTL", "10800"))
DEEP_TTL_DAILY = float(os.environ.get("TERMINAL_DEEP_TTL_DAILY", "43200"))
ERROR_BACKOFF = 15.0
# Presupuesto TOTAL de un refresco (s): los cargadores de la fuente se prueban
# en cadena solo mientras quede presupuesto (antes, 10–40 s si fallaban todos).
FETCH_BUDGET = float(os.environ.get("TERMINAL_FETCH_BUDGET", "12"))
# Lo máximo que espera una petición en frío (serie sin nada en caché).
COLD_WAIT = float(os.environ.get("TERMINAL_COLD_WAIT", "15"))
# Una serie pedida hace menos de esto (o seguida por un stream) está ACTIVA y se
# refresca sola en segundo plano (terminal_live.py).
ACTIVE_S = float(os.environ.get("TERMINAL_ACTIVE_S", "120"))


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
        """[(cargador(timeout) → DataFrame)] en orden de preferencia."""
        from profitlab.data import yahoo_direct as _yd
        from profitlab.data import yfinance as _yf
        loaders = [lambda to: _yf.intraday_bars(symbol, interval=interval, period=period, keep_tz=True, timeout=to),
                   lambda to: _yd.intraday_bars(symbol, interval=interval, period=period, keep_tz=True, timeout=to)]
        from profitlab import data as pdata
        plain = PLAIN_RE.match(symbol.replace("-", ".")) is not None
        if plain and interval != "1d" and pdata.vendor_name() not in ("yf", "yfinance", "demo", "mock", "offline"):
            # Devuelve hora de NY sin zona: to_wall la interpreta así.
            loaders.append(lambda to: pdata.intraday_bars(symbol, interval=interval, period=period))
        return loaders

    def get_bars(self, symbol: str, interval: str, period: str, budget: float | None = None) -> pd.DataFrame:
        """Prueba los cargadores en cadena dentro de un presupuesto TOTAL de
        tiempo: cada uno recibe como tope lo que queda (mín. 2 s) y, agotado el
        presupuesto, no se prueba el siguiente."""
        last: Exception | None = None
        deadline = time.monotonic() + (FETCH_BUDGET if budget is None else budget)
        for load in self._loaders(symbol, interval, period):
            left = deadline - time.monotonic()
            if left <= 0.5:
                last = last or TimeoutError("presupuesto agotado")
                break
            try:
                df = load(max(2.0, min(10.0, left)))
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
# Caché: descarga única y stale-while-revalidate
# ════════════════════════════════════════════════════════════════════════════
# · Con velas en caché una petición NUNCA espera a la fuente: se sirven (con su
#   `asof` real) y, si han vencido, se encarga UN refresco en segundo plano
#   (single-flight por serie, en un pool acotado). Solo la primera descarga de
#   una serie hace esperar, como mucho COLD_WAIT segundos.
# · La `version` de una serie solo cambia si cambian sus velas, y cada cambio
#   se anota con la hora de la primera vela afectada: así se sirven deltas
#   (`since` + `v`) y un ETag estable (304 si no hay nada nuevo).
# · Al terminar un refresco se avisa a los oyentes (el stream en vivo).
_VERSIONS = itertools.count(int(time.time() * 1000))   # únicas también entre reinicios
_CHANGES_KEEP = 64
FORCE_MIN_S = 5.0                       # «Actualizar» del usuario: como mucho cada 5 s


@dataclass
class _Series:
    lock: threading.Lock = field(default_factory=threading.Lock)
    df: Optional[pd.DataFrame] = None
    deep_at: float = 0.0
    tail_at: float = 0.0
    err_at: float = 0.0
    err_nodata: bool = False
    version: int = 0
    # (versión anterior, versión nueva, hora de la primera vela que cambió)
    changes: deque = field(default_factory=lambda: deque(maxlen=_CHANGES_KEEP))
    refreshing: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    seen: float = 0.0              # última petición (reloj real): serie ACTIVA
    updated: float = 0.0           # cuándo cambiaron sus velas por última vez (reloj real)
    inst: Optional[Inst] = None
    tf: Optional[TF] = None
    src_tz: Optional[str] = None   # zona horaria de la fuente (día de la cotización)


_SERIES: "OrderedDict[tuple, _Series]" = OrderedDict()
_SERIES_LOCK = threading.Lock()
_OUT: "OrderedDict[tuple, _View]" = OrderedDict()    # vistas serializadas por (símbolo, tf)
_OUT_LOCK = threading.Lock()
_PLAIN_BAD: dict[str, float] = {}       # tickers simples sin datos (caché negativa)
_PLAIN_OK: dict[str, float] = {}
PLAIN_BAD_TTL = 600.0
PLAIN_OK_TTL = 3600.0
_KEEP_ROWS = 40000                      # tope de filas por serie base (memoria)
_LISTENERS: list = []                   # fn(kind, key, changed): 'series' (key) | 'quote' (símbolo)
_pool_inst: Optional[ThreadPoolExecutor] = None
_pool_lock = threading.Lock()


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _cache_max() -> int:
    return _env_int("TERMINAL_CACHE_MAX", 400)


def _view_max() -> int:
    return max(8, _env_int("TERMINAL_VIEW_MAX", 96))


def _pool() -> ThreadPoolExecutor:
    """Pool de refrescos en segundo plano (acotado: TERMINAL_REFRESH_WORKERS)."""
    global _pool_inst
    with _pool_lock:
        if _pool_inst is None:
            _pool_inst = ThreadPoolExecutor(max_workers=max(1, _env_int("TERMINAL_REFRESH_WORKERS", 4)),
                                            thread_name_prefix="terminal-refresh")
        return _pool_inst


def add_listener(fn) -> None:
    if fn not in _LISTENERS:
        _LISTENERS.append(fn)


def remove_listener(fn) -> None:
    try:
        _LISTENERS.remove(fn)
    except ValueError:
        pass


def _notify(kind: str, key, changed: bool) -> None:
    for fn in list(_LISTENERS):
        try:
            fn(kind, key, changed)
        except Exception:  # noqa: BLE001 — un oyente roto no frena el refresco
            log.exception("terminal: oyente")


def clear_cache() -> None:
    drain(5.0)
    with _SERIES_LOCK:
        _SERIES.clear()
        _PLAIN_BAD.clear()
        _PLAIN_OK.clear()
    with _OUT_LOCK:
        _OUT.clear()
    with _QUOTES_LOCK:
        _QUOTES.clear()
    _SQ.clear()


def drain(timeout: float = 10.0) -> bool:
    """Espera a que terminen los refrescos en curso (tests y apagado)."""
    end = time.time() + timeout
    while True:
        with _SERIES_LOCK:
            busy = [e.done for e in _SERIES.values() if e.refreshing]
        with _QUOTES_LOCK:
            busy += [q.done for q in _QUOTES.values() if q.refreshing]
        if not busy:
            return True
        left = end - time.time()
        if left <= 0:
            return False
        for ev in busy:
            ev.wait(max(0.01, end - time.time()))


def _entry(key: tuple) -> _Series:
    with _SERIES_LOCK:
        e = _SERIES.get(key)
        if e is None:
            e = _SERIES[key] = _Series()
        _SERIES.move_to_end(key)
        while len(_SERIES) > _cache_max():
            old, _ = _SERIES.popitem(last=False)
            with _OUT_LOCK:
                for k in [k for k in _OUT if k[2] == old]:
                    _OUT.pop(k, None)
        return e


def _fetch_wall(provider: MarketDataProvider, inst: Inst, interval: str, period: str,
                meta: Optional[dict] = None) -> pd.DataFrame:
    raw = provider.get_bars(provider.symbol_for(inst), interval, period)
    if raw is None or not len(raw):
        raise NoData("vacío")
    tz = getattr(pd.to_datetime(raw["ts"]).dt, "tz", None)
    if inst.dynamic:
        # Ticker libre: solo acciones/ETF de bolsas de EE. UU.
        if tz is not None and str(tz) not in US_TZ:
            raise NoData("no es un valor de EE. UU.")
    if meta is not None:
        meta["tz"] = str(tz) if tz is not None else NY      # sin zona = hora de NY (to_wall)
    return to_wall(raw, inst.tz, interval == "1d", inst.has_volume, _BASE_SECONDS.get(interval))


def _period_s(period: str) -> float:
    m = re.match(r"^(\d+)(d|mo|y)$", (period or "").strip().lower())
    if not m:
        return float("inf")
    return int(m.group(1)) * {"d": 86400, "mo": 30 * 86400, "y": 365 * 86400}[m.group(2)]


def _needs(e: _Series, tf: TF, now: float) -> Optional[str]:
    """'deep' | 'tail' | None según lo vencida que esté la serie."""
    deep_ttl = DEEP_TTL_INTRADAY if tf.intraday else DEEP_TTL_DAILY
    if e.df is None or now - e.deep_at >= deep_ttl:
        return "deep"
    if now - e.tail_at >= tf.ttl:
        # La cola solo cubre lo reciente: tras mucho tiempo sin refrescar (serie
        # inactiva o servidor dormido) se rehace el historial, sin huecos.
        return "deep" if now - e.tail_at >= 0.25 * _period_s(tf.tail) else "tail"
    return None


def _first_change(old: Optional[pd.DataFrame], new: pd.DataFrame) -> Optional[int]:
    """Hora de la primera vela distinta entre `old` y `new` (None = iguales).
    Que la ventana avance (new empieza más tarde) no es un cambio; si `new`
    trae historial más antiguo, cambia todo (0)."""
    if old is None or not len(old) or not len(new):
        return 0
    a = old[COLS].to_numpy(dtype=float)
    b = new[COLS].to_numpy(dtype=float)
    if b[0, 0] < a[0, 0]:
        return 0
    a = a[int(np.searchsorted(a[:, 0], b[0, 0])):]
    m = min(len(a), len(b))
    same = (a[:m] == b[:m]) | (np.isnan(a[:m]) & np.isnan(b[:m]))
    bad = np.flatnonzero(~same.all(axis=1))
    if len(bad):
        k = int(bad[0])
        return int(min(a[k, 0], b[k, 0]))
    if len(a) == len(b):
        return None
    return int((a if len(a) > len(b) else b)[m, 0])


def _has_time(df: pd.DataFrame, t: int) -> bool:
    times = df["time"].to_numpy(dtype="int64")
    i = int(np.searchsorted(times, t))
    return i < len(times) and int(times[i]) == t


def _bump(e: _Series, df: pd.DataFrame, t: int) -> None:
    nv = next(_VERSIONS)
    e.changes.append((e.version, nv, int(t)))
    e.df, e.version, e.updated = df, nv, time.time()


def _refresh(e: _Series, inst: Inst, tf: TF, kind: str, now: float) -> Optional[bool]:
    """Descarga y fusiona (hilo del pool, SIN el lock durante la descarga).
    True/False = refresco correcto con/sin velas nuevas; None = falló."""
    provider = get_provider()
    meta: dict = {}
    changed = False
    try:
        if kind == "deep":
            df = _fetch_wall(provider, inst, tf.base, tf.deep, meta)
            if not len(df):
                raise NoData("vacío")
            with e.lock:
                t = _first_change(e.df, df)
                if t is not None:
                    _bump(e, df, t)
                    changed = True
                e.deep_at = e.tail_at = now
        else:
            tail = _fetch_wall(provider, inst, tf.base, tf.tail, meta)
            with e.lock:
                old = e.df
                if len(tail) > 1 and old is not None and len(old) and _has_time(old, int(tail["time"].iloc[0])):
                    # La primera vela del rango de la fuente llega incompleta (p. ej.
                    # volumen 0): si ya la tenemos, se conserva la nuestra.
                    tail = tail.iloc[1:]
                if len(tail) and old is not None and len(old):
                    t0 = int(tail["time"].iloc[0])
                    if t0 > int(old["time"].iloc[-1]):
                        # La cola no solapa (sesión nueva o serie parada): la última vela
                        # guardada pudo quedar a medias → el próximo refresco rehace el historial.
                        e.deep_at = 0.0
                    merged = pd.concat([old[old["time"] < t0], tail], ignore_index=True)
                    if len(merged) > _KEEP_ROWS:
                        merged = merged.iloc[-_KEEP_ROWS:].reset_index(drop=True)
                    t = _first_change(old, merged)
                    if t is not None:
                        _bump(e, merged, t)
                        changed = True
                e.tail_at = now
        with e.lock:
            e.src_tz = meta.get("tz") or e.src_tz
            e.err_at, e.err_nodata = 0.0, False
        return changed
    except NoData:
        with e.lock:
            e.err_at, e.err_nodata = now, True
    except Exception as ex:  # noqa: BLE001 — el detalle no sale del servidor
        with e.lock:
            e.err_at, e.err_nodata = now, False
        log.warning("terminal %s %s: %s", inst.symbol, tf.base, type(ex).__name__)
    return None


def _run(key: tuple, e: _Series, inst: Inst, tf: TF, kind: str, now: Optional[float]) -> None:
    res = None
    try:
        res = _refresh(e, inst, tf, kind, time.time() if now is None else now)
    finally:
        with e.lock:
            e.refreshing = False
            ev = e.done
        ev.set()
    if res is not None:
        _notify("series", key, res)


def _schedule(key: tuple, e: _Series, inst: Inst, tf: TF, kind: str, now: Optional[float] = None) -> threading.Event:
    """Encarga UN refresco (single-flight): si ya hay uno en vuelo, devuelve su evento."""
    with e.lock:
        if e.refreshing:
            return e.done
        e.refreshing, e.done = True, threading.Event()
        ev = e.done
    try:
        _pool().submit(_run, key, e, inst, tf, kind, now)
    except RuntimeError:                  # pool cerrado (apagado del proceso)
        with e.lock:
            e.refreshing = False
        ev.set()
    return ev


def series_key(inst: Inst, tf: TF, provider: Optional[MarketDataProvider] = None) -> tuple:
    provider = provider or get_provider()
    return (provider.name, provider.symbol_for(inst), inst.tz, tf.base, tf.deep, inst.has_volume)


def _base(inst: Inst, tf: TF, now: float | None = None, force: bool = False):
    """(df, asof, version, key, changes) de la serie base de `tf`. Sirve la
    caché y encarga el refresco en segundo plano; solo espera en frío (o si el
    usuario pide «Actualizar», con tope)."""
    key = series_key(inst, tf)
    e = _entry(key)
    t = time.time() if now is None else now
    e.seen = time.time()
    if e.inst is None:
        e.inst, e.tf = inst, tf
    if e.df is None:
        if t - e.err_at < ERROR_BACKOFF:
            # Falló hace muy poco: no se insiste.
            raise NoData("vacío") if e.err_nodata else Unavailable("fuente no disponible")
        _schedule(key, e, inst, tf, "deep", now).wait(COLD_WAIT)
        if e.df is None:
            # Error, o la descarga sigue en curso pasado el tope (la próxima petición la tendrá).
            raise NoData("vacío") if (e.err_nodata and not e.refreshing) else Unavailable("fuente no disponible")
    else:
        kind = _needs(e, tf, t)
        if force and kind is None and t - e.tail_at >= FORCE_MIN_S:
            kind = "tail"
        if kind and t - e.err_at >= ERROR_BACKOFF:
            ev = _schedule(key, e, inst, tf, kind, now)
            if force:
                ev.wait(COLD_WAIT)
    with e.lock:
        return e.df, e.tail_at, e.version, key, tuple(e.changes)


# ── Vistas serializadas por (símbolo, tf, versión) ──────────────────────────
@dataclass
class _View:
    version: int
    times: np.ndarray            # hora de cada vela (int64)
    df: pd.DataFrame             # velas (sin redondear) para get_bars()
    bars: bytes                  # JSON de las velas redondeadas: [{"time":…},…]
    starts: np.ndarray           # posición de cada vela dentro de `bars`
    partial: bool
    bar_time: Optional[int] = None   # hora REAL (epoch UTC) del inicio de la última vela
    gz: tuple = (None, b"")      # (asof, cuerpo completo comprimido)


_TF_SECONDS = {"1m": 60, "2m": 120, "3m": 180, "5m": 300, "10m": 600, "15m": 900, "30m": 1800, "1h": 3600,
               "2h": 7200, "4h": 14400, "1D": 86400, "1W": 7 * 86400, "1M": 31 * 86400}


def wall_to_utc(t_wall: int, tz: str) -> Optional[int]:
    """Segundos de HORA DE PARED de `tz` (convención de las velas) → epoch UTC real."""
    try:
        ts = pd.Timestamp(int(t_wall), unit="s").tz_localize(tz, ambiguous=True, nonexistent="shift_forward")
        return int(ts.timestamp())
    except Exception:  # noqa: BLE001
        return None


def price_digits(inst: Inst) -> int:
    """Dígitos de precio que salen del API (los del instrumento; 4 en tickers libres)."""
    return 4 if inst.dynamic else int(inst.decimals)


def _dumps(obj) -> bytes:
    if _orjson is not None:
        return _orjson.dumps(obj)
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()


def _serialize(df: pd.DataFrame, digits: int) -> tuple[bytes, np.ndarray]:
    """Velas → JSON compacto (precios a `digits` decimales; 4212.39990234375 →
    4212.4) y la posición de cada vela para servir cualquier cola sin rehacerlo."""
    n = len(df)
    if not n:
        return b"[]", np.zeros(0, dtype=np.int64)
    t = df["time"].to_numpy(dtype="int64").tolist()
    o, h, lo, c = (np.round(df[k].to_numpy(dtype=float), digits).tolist() for k in ("open", "high", "low", "close"))
    v = df["volume"].to_numpy(dtype=float)
    v = np.where(np.isfinite(v), v, 0.0).tolist()
    frags = [f'{{"time":{a},"open":{b!r},"high":{cc!r},"low":{d!r},"close":{ee!r},"volume":'
             f'{int(f) if f.is_integer() and abs(f) < 1e15 else repr(f)}}}'
             for a, b, cc, d, ee, f in zip(t, o, h, lo, c, v)]
    lens = np.fromiter((len(s) for s in frags), dtype=np.int64, count=n)
    starts = np.empty(n, dtype=np.int64)
    starts[0] = 1
    if n > 1:
        starts[1:] = 1 + np.cumsum(lens[:-1] + 1)
    return ("[" + ",".join(frags) + "]").encode(), starts


def _view(inst: Inst, tf: TF, base: pd.DataFrame, version: int, key: tuple) -> _View:
    cap = max_bars()
    okey = (inst.symbol, tf.key, key, cap)
    with _OUT_LOCK:
        hit = _OUT.get(okey)
        if hit is not None and hit.version == version:
            _OUT.move_to_end(okey)
            return hit
    out = apply_tf(base, tf, inst)
    capped = len(out) > cap
    if capped:
        out = out.iloc[-cap:]
    out = out.reset_index(drop=True)
    body, starts = _serialize(out, price_digits(inst))
    times = out["time"].to_numpy(dtype="int64")
    v = _View(version, times, out, body, starts, bool(tf.intraday or capped),
              wall_to_utc(int(times[-1]), inst.tz) if len(times) else None)
    with _OUT_LOCK:
        _OUT[okey] = v
        _OUT.move_to_end(okey)
        while len(_OUT) > _view_max():
            _OUT.popitem(last=False)
    return v


def _load(symbol: str, tf_key: str, force: bool = False, now: float | None = None):
    tf = parse_tf(tf_key)
    inst = resolve(symbol)
    if inst.dynamic:
        bad = _PLAIN_BAD.get(inst.symbol)
        if bad and (time.time() - bad) < PLAIN_BAD_TTL:
            raise NoData(f"Sin datos para {inst.symbol}")
    try:
        base, asof, version, key, changes = _base(inst, tf, now, force)
    except NoData:
        if inst.dynamic:
            _PLAIN_BAD[inst.symbol] = time.time()
        raise NoData(f"Sin datos para {inst.symbol} en {tf.key}") from None
    if inst.dynamic:
        _PLAIN_OK[inst.symbol] = time.time()
    return inst, tf, _view(inst, tf, base, version, key), asof, changes


def get_bars(symbol: str, tf_key: str, force: bool = False, now: float | None = None) -> dict:
    """BarsResponse de types.ts: {symbol, tf, bars, asof, partial} (uso interno:
    precios sin redondear)."""
    inst, tf, view, asof, _ = _load(symbol, tf_key, force, now)
    return {"symbol": inst.symbol, "tf": tf.key, "bars": bars_payload(view.df),
            "asof": int(asof) if asof else None, "partial": view.partial}


def _delta_index(view: _View, changes: tuple, since: Optional[int], v: Optional[int]) -> Optional[int]:
    """Índice de la primera vela a enviar para (since, v); None = todas.
      · since: velas con time ≥ since (la vela en curso incluida).
      · v: versión que tiene el cliente; si desde entonces cambió algo ANTES de
        `since` (una vela corregida), se envía desde ahí. Versión desconocida
        (muy vieja o de otro proceso) → todas."""
    if since is None:
        return None
    times = view.times
    i = int(np.searchsorted(times, since, "left"))
    if v is not None and v != view.version:
        chain = list(changes)
        k = next((j for j, c in enumerate(chain) if c[0] == v), None)
        if k is None:
            return None
        t = min(c[2] for c in chain[k:])
        j = int(np.searchsorted(times, t, "right")) - 1     # vela (o tramo agregado) que contiene t
        if j < 0:
            return None
        i = min(i, j)
    return i if i > 0 else None


def _payload(inst: Inst, tf: TF, view: _View, asof, changes: tuple,
             since: Optional[int], v: Optional[int]) -> tuple[dict, bytes]:
    """(cabecera, JSON de las velas) de una respuesta completa o incremental."""
    i = _delta_index(view, changes, since, v)
    n = len(view.times)
    if i is None:
        frm, bars = (int(view.times[0]) if n else None), view.bars
    elif i < n:
        frm, bars = int(view.times[i]), b"[" + view.bars[int(view.starts[i]):-1] + b"]"
    else:
        frm, bars = int(since), b"[]"
    head = {"symbol": inst.symbol, "tf": tf.key, "asof": int(asof) if asof else None,
            "bar_time": view.bar_time, "bar_s": _TF_SECONDS.get(tf.key),
            "partial": view.partial, "version": view.version, "delta": i is not None, "from": frm}
    return head, bars


def _join(head: dict, bars: bytes) -> bytes:
    return _dumps(head)[:-1] + b',"bars":' + bars + b"}"


def etag_matches(if_none_match: Optional[str], etag: str) -> bool:
    """If-None-Match (comparación débil, RFC 9110) contra el ETag actual."""
    if not if_none_match:
        return False
    norm = lambda x: x.strip().removeprefix("W/")  # noqa: E731
    return any(x.strip() == "*" or norm(x) == norm(etag) for x in if_none_match.split(","))


def bars_body(symbol: str, tf_key: str, since: Optional[int] = None, v: Optional[int] = None,
              force: bool = False, gzip_ok: bool = False, now: float | None = None,
              if_none_match: Optional[str] = None) -> dict:
    """Respuesta de /bars YA serializada: {body, etag, asof, version, encoding}.
    Sin `since` = todas las velas (compatible con el cliente anterior); con
    `since` (+ `v`) = solo lo nuevo o cambiado, con `delta: true` y `from`
    (el cliente sustituye sus velas con time ≥ from por las recibidas).
    Si `if_none_match` coincide con el ETag → body None (304, sin serializar nada)."""
    inst, tf, view, asof, changes = _load(symbol, tf_key, force, now)
    head, bars = _payload(inst, tf, view, asof, changes, since, v)
    etag = f'W/"{tf.key}.{view.version}.{head["from"] if head["delta"] else "a"}.{max_bars()}"'
    if etag_matches(if_none_match, etag):
        return {"body": None, "etag": etag, "asof": head["asof"], "version": view.version, "encoding": None}
    body = _join(head, bars)
    enc = None
    if gzip_ok and not head["delta"] and len(body) >= 1024:
        # El cuerpo completo se comprime una vez por (versión, asof) y se reutiliza.
        a, gz = view.gz
        if a != (head["asof"], len(body)):
            gz = gzip.compress(body, compresslevel=6, mtime=0)
            view.gz = ((head["asof"], len(body)), gz)
        body, enc = gz, "gzip"
    return {"body": body, "etag": etag, "asof": head["asof"], "version": view.version, "encoding": enc}


def peek_frame(symbol: str, tf_key: str, since: Optional[int] = None, v: Optional[int] = None,
               touch: bool = True) -> Optional[dict]:
    """Estado de (símbolo, tf) SOLO desde la caché (nunca descarga): para el
    stream. {head, bars (bytes JSON), key, updated, last} o None si no hay velas.
    `touch` marca la serie como activa (la mantiene al día el bucle de fondo)."""
    tf = parse_tf(tf_key)
    inst = resolve(symbol)
    key = series_key(inst, tf)
    with _SERIES_LOCK:
        e = _SERIES.get(key)
    if e is None:
        return None
    if touch:
        e.seen = time.time()
    with e.lock:
        base, asof, version, changes, updated = e.df, e.tail_at, e.version, tuple(e.changes), e.updated
    if base is None:
        return None
    view = _view(inst, tf, base, version, key)
    head, bars = _payload(inst, tf, view, asof, changes, since, v)
    last = int(view.times[-1]) if len(view.times) else None
    return {"head": head, "bars": bars, "key": key, "updated": updated, "last": last}


def frame_key(symbol: str, tf_key: str) -> tuple:
    """Clave de la serie base que alimenta (símbolo, tf)."""
    return series_key(resolve(symbol), parse_tf(tf_key))


def ensure_frame(symbol: str, tf_key: str) -> bool:
    """Carga (en frío, con tope) la serie de (símbolo, tf) si aún no está."""
    try:
        _load(symbol, tf_key)
        return True
    except Exception:  # noqa: BLE001
        return False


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
# Sin lock global: cada símbolo lleva su entrada (descarga única por símbolo) y
# se sirve SIEMPRE lo último bueno, refrescando en segundo plano. Si el gráfico
# ya tiene en caché una serie intradía del instrumento, la cotización sale de
# ella (las mismas velas, sin descarga aparte).
QUOTES_TTL = 30.0
MAX_QUOTES = 40


@dataclass
class _QuoteEntry:
    lock: threading.Lock = field(default_factory=threading.Lock)
    at: float = 0.0                # último intento de descarga (reloj de `now`)
    q: Optional[dict] = None       # última cotización buena (no se borra si falla un refresco)
    refreshing: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    seen: float = 0.0              # última petición (reloj real): símbolo activo


_QUOTES: dict[str, _QuoteEntry] = {}
_QUOTES_LOCK = threading.Lock()    # solo protege el diccionario
_SQ: dict[str, tuple] = {}         # símbolo → (serie, versión, cotización derivada)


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
    último precio se omite (None).
      asof = cuándo se consultó (se mantiene por compatibilidad) · bar_time =
      hora REAL (epoch UTC) del inicio de la vela de `last` · bar_s = su duración.
    La frescura del dato se mide con bar_time, nunca con asof."""
    if raw is None or not len(raw):
        return None
    ts = pd.to_datetime(raw["ts"])
    # Hora real: con zona, la suya; sin zona, la convención del motor (hora de NY).
    aware = ts if ts.dt.tz is not None else ts.dt.tz_localize(NY, ambiguous="NaT", nonexistent="shift_forward")
    utc = ((aware.dt.tz_convert("UTC") - pd.Timestamp("1970-01-01", tz="UTC")) / pd.Timedelta(seconds=1)).to_numpy(dtype=float)
    if ts.dt.tz is not None:
        ts = ts.dt.tz_localize(None)              # hora local de la bolsa
    d = pd.DataFrame({"ts": ts.to_numpy(), "utc": utc,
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
    dg = price_digits(inst)                       # precios a los dígitos del instrumento
    rnd = lambda x, n=dg: None if x is None else round(float(x), n)  # noqa: E731
    bt = float(today["utc"].iloc[-1])
    steps = np.diff(d["utc"].to_numpy(dtype=float)[-6:])
    steps = steps[np.isfinite(steps) & (steps > 0)]
    return {"symbol": inst.symbol, "last": rnd(last), "change": rnd(change), "change_pct": rnd(pct, 4),
            "high": rnd(today[["high", "open", "close"]].to_numpy().max()),
            "low": rnd(today[["low", "open", "close"]].to_numpy().min()),
            "volume": vol, "asof": int(asof),
            "bar_time": int(bt) if math.isfinite(bt) else None,
            "bar_s": int(min(steps.min(), 86400)) if len(steps) else None}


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


def _quote_entry(sym: str) -> _QuoteEntry:
    with _QUOTES_LOCK:
        qe = _QUOTES.get(sym)
        if qe is None:
            if len(_QUOTES) > 4000:            # acotado: fuera los que nadie mira
                for s in sorted(_QUOTES, key=lambda k: _QUOTES[k].seen)[:2000]:
                    if not _QUOTES[s].refreshing:
                        _QUOTES.pop(s, None)
            qe = _QUOTES[sym] = _QuoteEntry()
        return qe


def _quote_from_wall(inst: Inst, df: pd.DataFrame, src_tz: str, asof: float) -> Optional[dict]:
    """quote_from_intraday sobre una serie YA en hora de pared: se devuelve al
    reloj de la fuente para que el «día» sea el mismo que en la descarga."""
    d = df.iloc[-8000:]
    ts = (pd.to_datetime(d["time"].to_numpy(dtype="int64"), unit="s")
          .tz_localize(inst.tz, ambiguous="NaT", nonexistent="NaT").tz_convert(src_tz))
    raw = pd.DataFrame({"ts": ts, **{c: d[c].to_numpy(dtype=float) for c in ("open", "high", "low", "close", "volume")}})
    return quote_from_intraday(inst, raw[raw["ts"].notna()], asof)


def _series_quote(inst: Inst) -> Optional[dict]:
    """Cotización a partir de la serie intradía cacheada más fresca del
    instrumento (None si no hay ninguna). Se recalcula solo si cambia la serie."""
    try:
        psym = get_provider().symbol_for(inst)
    except Exception:  # noqa: BLE001
        return None
    best, best_k = None, None
    with _SERIES_LOCK:
        for k, e in _SERIES.items():
            if (k[1] == psym and k[2] == inst.tz and k[3] != "1d" and e.df is not None and e.src_tz
                    and (best is None or (e.tail_at, -_BASE_SECONDS[k[3]]) > (best.tail_at, -_BASE_SECONDS[best_k[3]]))):
                best, best_k = e, k
    if best is None:
        return None
    with best.lock:
        df, ver, asof, tz = best.df, best.version, best.tail_at, best.src_tz
    hit = _SQ.get(inst.symbol)
    if hit is not None and hit[0] is best and hit[1] == ver:
        q = hit[2]
    else:
        try:
            q = _quote_from_wall(inst, df, tz, asof)
        except Exception as ex:  # noqa: BLE001
            log.warning("terminal quote %s: %s", inst.symbol, type(ex).__name__)
            q = None
        _SQ[inst.symbol] = (best, ver, q)
    return None if q is None else {**q, "asof": int(asof)}


def _fresher(a: Optional[dict], b: Optional[dict]) -> Optional[dict]:
    if a is None:
        return b
    if b is None:
        return a
    return a if a["asof"] >= b["asof"] else b


def _download_quotes(items: list, t: float) -> None:
    """Descarga y guarda las cotizaciones de [(inst, entrada)] (ya marcadas
    `refreshing`). Una cotización buena no se pierde si falla un refresco."""
    provider = get_provider()
    data: dict = {}
    try:
        data = provider.get_quote(sorted({provider.symbol_for(i) for i, _ in items}))
    except Exception as e:  # noqa: BLE001
        log.warning("terminal quotes: %s", type(e).__name__)
    finally:
        for i, qe in items:
            try:
                q = quote_from_intraday(i, data.get(provider.symbol_for(i)), t)
            except Exception:  # noqa: BLE001
                q = None
            with qe.lock:
                changed = q is not None and qe.q != q
                if q is not None:
                    qe.q = q
                qe.at = t if q is not None else t - QUOTES_TTL + ERROR_BACKOFF
                qe.refreshing = False
                ev = qe.done
            ev.set()
            if q is not None:
                _notify("quote", i.symbol, changed)


def _claim(qe: _QuoteEntry) -> bool:
    with qe.lock:
        if qe.refreshing:
            return False
        qe.refreshing, qe.done = True, threading.Event()
        return True


def _schedule_quote(inst: Inst, qe: _QuoteEntry, now: Optional[float] = None) -> None:
    if not _claim(qe):
        return
    t = time.time() if now is None else now
    try:
        _pool().submit(_download_quotes, [(inst, qe)], t)
    except RuntimeError:
        with qe.lock:
            qe.refreshing = False
        qe.done.set()


def _quote_insts(symbols: list[str]) -> list[Inst]:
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
    return insts


def quote_peek(symbol: str, touch: bool = True) -> Optional[dict]:
    """Cotización SOLO desde la caché (para el stream): nunca descarga. `touch`
    la marca como activa (el bucle de fondo la mantiene al día)."""
    try:
        inst = resolve(symbol)
    except UnknownSymbol:
        return None
    with _QUOTES_LOCK:
        qe = _QUOTES.get(inst.symbol)
    if touch:
        qe = qe or _quote_entry(inst.symbol)
        qe.seen = time.time()
    return _fresher(_series_quote(inst), qe.q if qe else None)


def get_quotes(symbols: list[str], now: float | None = None) -> list[dict]:
    insts = _quote_insts(symbols)
    t = time.time() if now is None else now
    out: dict[str, dict] = {}
    cold: list[Inst] = []
    for i in insts:
        qe = _quote_entry(i.symbol)
        qe.seen = time.time()
        sq = _series_quote(i)
        best = _fresher(sq, qe.q)
        if best is not None:
            out[i.symbol] = best
            # Si la serie del gráfico ya está al día no hace falta otra descarga.
            if not (sq is not None and t - sq["asof"] < QUOTES_TTL) and t - qe.at >= QUOTES_TTL:
                _schedule_quote(i, qe, now)
        elif t - qe.at >= QUOTES_TTL or qe.refreshing:
            cold.append(i)
    if cold:
        # En frío no hay nada que servir: se descargan juntos (en paralelo) y,
        # si otra petición ya los está pidiendo, se espera a esa misma descarga.
        mine, waits = [], []
        for i in cold:
            qe = _quote_entry(i.symbol)
            if _claim(qe):
                mine.append((i, qe))
            else:
                waits.append(qe.done)
        if mine:
            _download_quotes(mine, t)
        for ev in waits:
            ev.wait(COLD_WAIT)
        for i in cold:
            q = _quote_entry(i.symbol).q
            if q is not None:
                out[i.symbol] = q
    return [out[i.symbol] for i in insts if i.symbol in out]


def refresh_active(now: float | None = None) -> int:
    """Encarga el refresco de las series y cotizaciones ACTIVAS que han vencido
    (lo llama el bucle de terminal_live cada segundo). Devuelve cuántos."""
    t = time.time() if now is None else now
    real = time.time()
    n = 0
    with _SERIES_LOCK:
        items = [(k, e) for k, e in _SERIES.items() if e.inst is not None and real - e.seen <= ACTIVE_S]
    for k, e in items:
        if e.df is None or e.refreshing or t - e.err_at < ERROR_BACKOFF:
            continue
        kind = _needs(e, e.tf, t)
        if kind:
            _schedule(k, e, e.inst, e.tf, kind, now)
            n += 1
    with _QUOTES_LOCK:
        qs = [(s, q) for s, q in _QUOTES.items() if real - q.seen <= ACTIVE_S]
    for s, qe in qs:
        if qe.refreshing or t - qe.at < QUOTES_TTL:
            continue
        try:
            inst = resolve(s)
        except UnknownSymbol:
            continue
        sq = _series_quote(inst)
        if sq is not None and t - sq["asof"] < QUOTES_TTL:
            continue
        _schedule_quote(inst, qe, now)
        n += 1
    return n


def stats() -> dict:
    """Estado de la caché (diagnóstico; sin nada del proveedor)."""
    real = time.time()
    with _SERIES_LOCK:
        series = list(_SERIES.values())
    return {"series": len(series), "active": sum(1 for e in series if real - e.seen <= ACTIVE_S),
            "refreshing": sum(1 for e in series if e.refreshing), "views": len(_OUT), "quotes": len(_QUOTES)}


# ── Instantánea para el evaluador de alertas (servidor a servidor) ──────────
# El cron de alertas del Aula pide UNA vez por minuto, para todos los símbolos
# con alertas activas: último precio, el recorrido reciente (máximo y mínimo de
# las últimas velas de 1m, para detectar cruces que ocurrieron entre dos
# evaluaciones) y, por temporalidad pedida, la vela en curso y la última CERRADA.
# Reutiliza la caché de velas (misma descarga que los gráficos).
SNAP_PATH_BARS = 30
SNAP_BASES = ("1m", "5m", "15m")         # si no hay 1m, la base más fina disponible
MAX_SNAP_FRAMES = 80


def wall_now(tz: str, now: float | None = None) -> int:
    """Ahora en segundos de HORA DE PARED del reloj `tz` (convención de las velas)."""
    ts = pd.Timestamp(time.time() if now is None else now, unit="s", tz="UTC").tz_convert(tz).tz_localize(None)
    return int((ts - EPOCH) // pd.Timedelta(seconds=1))


def tf_next_start(tf: TF, t: int) -> int:
    """Inicio de la vela siguiente a la que empieza en `t` (hora de pared)."""
    if tf.agg == "W" or tf.key == "1W":
        return t + 7 * 86400
    if tf.agg == "M" or tf.key == "1M":
        d = pd.Timestamp(t, unit="s")
        nxt = (d.replace(day=1) + pd.offsets.MonthBegin(1)).normalize()
        return int((nxt - EPOCH) // pd.Timedelta(seconds=1))
    if not tf.intraday:
        return t + 86400
    minutes = int(tf.agg) if isinstance(tf.agg, int) else _BASE_SECONDS[tf.base] // 60
    return t + minutes * 60


def parse_frames(raw: str) -> list[tuple[str, str]]:
    """'XAUUSD:15m,NAS100:1h' → [(símbolo, tf)] validados (sin repetir)."""
    out: list[tuple[str, str]] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        sym, _, tf = part.partition(":")
        s = _norm_text(sym)
        if not re.match(r"^[A-Z0-9.\-]{1,16}$", s) or tf.strip() not in TIMEFRAMES:
            raise ValueError("Temporalidad o símbolo no válido")
        if (s, tf.strip()) not in out:
            out.append((s, tf.strip()))
    if len(out) > MAX_SNAP_FRAMES:
        raise ValueError(f"Máximo {MAX_SNAP_FRAMES} temporalidades por petición")
    return out


def _bar(b: dict) -> dict:
    return {"time": int(b["time"]), "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"]}


def _snap_frame(inst: Inst, tf_key: str, now: float) -> dict:
    """Vela en curso y última vela CERRADA de (inst, tf). Una vela se da por
    cerrada cuando el dato del servidor (asof) ya es posterior a su final, así
    su cierre es definitivo y no el de un refresco anterior."""
    tf = parse_tf(tf_key)
    resp = get_bars(inst.symbol, tf.key, now=now)
    bars = resp["bars"]
    if not bars:
        raise NoData("vacío")
    asof_wall = wall_now(inst.tz, resp["asof"] or now)
    last = bars[-1]
    end = tf_next_start(tf, int(last["time"]))
    if asof_wall >= end:
        closed, closed_end, current = last, end, end
    else:
        closed = bars[-2] if len(bars) >= 2 else None
        closed_end, current = int(last["time"]), int(last["time"])
    return {"bar": current,
            "closed": ({**_bar(closed), "end": closed_end} if closed else None)}


def _snap_symbol(inst: Inst, tfs: list[str], now: float) -> dict:
    base, down = None, False
    for key in SNAP_BASES:
        try:
            resp = get_bars(inst.symbol, key, now=now)
        except NoData:
            continue
        except Unavailable:
            down = True
            continue
        if resp["bars"]:
            base = (key, resp["bars"])
            break
    if base is None:
        raise Unavailable("fuente no disponible") if down else NoData("vacío")
    key, bars = base
    tail = bars[-SNAP_PATH_BARS:]
    last = tail[-1]
    item = {"symbol": inst.symbol, "decimals": inst.decimals,
            "price": float(last["close"]), "time": int(last["time"]),
            "step": _BASE_SECONDS[key], "now": wall_now(inst.tz, now),
            "path": [[int(b["time"]), float(b["high"]), float(b["low"])] for b in tail],
            "frames": {}}
    for tf_key in tfs:
        try:
            item["frames"][tf_key] = _snap_frame(inst, tf_key, now)
        except Exception as e:  # noqa: BLE001 — sin esa temporalidad: el resto sirve
            log.warning("terminal snapshot %s %s: %s", inst.symbol, tf_key, type(e).__name__)
    return item


def snapshot(symbols: list[str], frames: list[tuple[str, str]] | None = None,
             now: float | None = None) -> dict:
    """{asof, items:[…], missing:[{symbol, reason}]} · reason: 'unknown' (no
    existe), 'nodata' (la fuente no lo sirve) o 'unavailable' (fallo temporal)."""
    from concurrent.futures import ThreadPoolExecutor

    now = time.time() if now is None else now
    want: dict[str, list[str]] = {}
    for s, tf in frames or []:
        want.setdefault(s, []).append(tf)
    missing: list[dict] = []
    jobs: list[tuple[str, Inst]] = []
    for s in symbols:
        try:
            inst = resolve(s)
        except UnknownSymbol:
            missing.append({"symbol": s, "reason": "unknown"})
            continue
        if inst.dynamic and not plain_ticker_exists(inst.symbol):
            missing.append({"symbol": s, "reason": "nodata"})
            continue
        jobs.append((s, inst))

    def one(job):
        s, inst = job
        try:
            return s, _snap_symbol(inst, want.get(s, []), now), None
        except NoData:
            return s, None, "nodata"
        except Exception as e:  # noqa: BLE001 — el detalle no sale del servidor
            log.warning("terminal snapshot %s: %s", inst.symbol, type(e).__name__)
            return s, None, "unavailable"

    items: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(jobs)))) as ex:
        for s, item, reason in ex.map(one, jobs):
            if item is None:
                missing.append({"symbol": s, "reason": reason})
            else:
                item["requested"] = s
                items.append(item)
    return {"asof": int(now), "items": items, "missing": missing}
