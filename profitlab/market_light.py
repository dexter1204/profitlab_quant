"""Market Data Light — panel de los activos que se operan a diario.

No es un terminal de datos generalista: seis paneles fijos (bonos, oro,
petróleo, índices, BTC y correlaciones) con datos REALES y marca blanca.

Fuentes
-------
  · Mercado (intradía y diario): la capa del Trading Terminal
    (`profitlab.terminal_data`: catálogo, proveedor enchufable y caché con
    descarga única). Aquí NO hay proveedores propios: se piden velas al terminal.
    El nombre de la fuente comercial nunca sale del API.
  · Bonos (diario oficial): Departamento del Tesoro de EE. UU.
    (`profitlab.treasury`). Es una institución oficial y se cita como fuente.

Disponibilidad (catálogo del terminal a 2026-12-09)
---------------------------------------------------
  XAUUSD, WTI, BRENT, NAS100, US30, SPX500, BTCUSD → catálogo (intradía + diario).
  US10Y, US30Y → catálogo: RENDIMIENTO (%) intradía de mercado; además diario oficial.
  US02Y → NO está en el catálogo intradía: solo diario oficial del Tesoro.
  DXY   → NO está en el catálogo. Se pide por la MISMA capa del terminal con una
          entrada local (`EXTRA`) que usa la simbología de la fuente por defecto;
          si algún día entra en el catálogo, se usa el del catálogo (prioridad).

Convenciones
------------
  · Tiempos de vela: segundos de HORA DE PARED del mercado interpretada como
    UTC (igual que el terminal). `asof` en cambio es epoch REAL (UTC) del dato:
    inicio de la última vela intradía convertido desde la hora de pared, o
    15:30 ET de la fecha del dato oficial del Tesoro.
  · Rendimientos de precio: logarítmicos, ln(Pt / Pt−1).
  · Rendimientos de BONOS (yields): cambios en PUNTOS BÁSICOS, (yt − yt−1)·100.
    Nunca rendimientos logarítmicos de un yield.
  · Volatilidad realizada: desviación típica muestral (ddof=1) de los
    rendimientos log diarios de cierre en una ventana de N sesiones, anualizada
    con √252 (√365 en cripto, que cotiza todos los días), en %.
  · Correlación: por pares, alineando NIVELES por marca de tiempo exacta
    (intersección, sin rellenar huecos) y calculando los rendimientos sobre las
    observaciones comunes; se descartan los saltos mayores que el paso nominal
    (1h: exactamente 1 h; 1D: hasta 6 días naturales). Pearson sobre
    rendimientos, o Spearman (Pearson de los rangos). n = observaciones usadas.
"""

from __future__ import annotations

import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np
import pandas as pd

from profitlab import terminal_data as td
from profitlab import treasury

log = logging.getLogger("profitlab.market_light")

DAY = 86400
HOUR = 3600

# Entradas locales para lo que el catálogo del terminal no tiene (ver arriba).
EXTRA: dict[str, td.Inst] = {
    "DXY": td.Inst("DXY", "Índice dólar (DXY)", "forex", 3, False, "24x5", "DX-Y.NYB"),
}

NAMES = {
    "XAUUSD": "Oro", "WTI": "Petróleo WTI", "BRENT": "Petróleo Brent", "NAS100": "Nasdaq 100",
    "US30": "Dow Jones 30", "SPX500": "S&P 500", "BTCUSD": "Bitcoin", "DXY": "Índice dólar (DXY)",
    "US02Y": "Bono EE. UU. 2 años", "US10Y": "Bono EE. UU. 10 años", "US30Y": "Bono EE. UU. 30 años",
}

# Qué es exactamente cada serie (no es lo mismo el spot que un futuro continuo).
INSTRUMENT_INFO = {
    "XAUUSD": ("futuro_continuo", "Futuro del oro (COMEX), primer vencimiento: no es el spot; cotiza con "
                                  "prima sobre el contado y la serie salta en cada cambio de contrato."),
    "WTI": ("futuro_continuo", "Futuro WTI (NYMEX), primer vencimiento; la serie salta en cada cambio de contrato."),
    "BRENT": ("futuro_continuo", "Futuro Brent (ICE), primer vencimiento; la serie salta en cada cambio de contrato."),
    "NAS100": ("indice_contado", "Índice al contado (no el futuro ni un CFD); solo horario regular de NY."),
    "US30": ("indice_contado", "Índice al contado (no el futuro ni un CFD); solo horario regular de NY."),
    "SPX500": ("indice_contado", "Índice al contado (no el futuro ni un CFD); solo horario regular de NY."),
    "BTCUSD": ("cripto_contado", "Bitcoin al contado en USD; cotiza 24/7."),
    "DXY": ("indice", "Índice dólar de ICE (DXY), no un ETF."),
}

# Símbolos de la matriz de correlaciones y cómo se transforman. CORR_SYMBOLS es
# la selección por defecto; CORR_ALLOWED, lo que se puede pedir con `symbols`.
CORR_SYMBOLS = ("XAUUSD", "DXY", "US10Y", "US02Y", "WTI", "NAS100", "US30", "BTCUSD")
CORR_ALLOWED = CORR_SYMBOLS + ("US30Y", "SPX500", "BRENT")
YIELD_SYMBOLS = {"US02Y": "2Y", "US10Y": "10Y", "US30Y": "30Y"}   # → plazo oficial
CORR_WINDOWS = (20, 60, 120, 250)
CORR_TFS = ("1h", "1D")
CORR_METHODS = ("pearson", "spearman")
MIN_OBS = 10                         # por debajo no se publica correlación

PPY_DEFAULT, PPY_CRYPTO = 252, 365
VOL_WINDOWS = (20, 60)
MAX_YIELD_PCT = 25.0                 # rendimiento (%) plausible de un bono del Tesoro
DAILY_MAX_GAP = 6 * DAY              # salto máximo entre dos sesiones comunes (1D)


# ════════════════════════════════════════════════════════════════════════════
# Utilidades puras
# ════════════════════════════════════════════════════════════════════════════
def num(x, nd: int | None = None) -> Optional[float]:
    """float finito (o None). Redondea si se pide."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    return round(v, nd) if nd is not None else v


def wall_to_epoch(t: int, tz: str) -> int:
    """Segundos de hora de pared (convención de las velas) → epoch UTC real."""
    ts = pd.Timestamp(int(t), unit="s").tz_localize(tz, ambiguous=True, nonexistent="shift_forward")
    return int(ts.timestamp())


def wall_now(tz: str, now: float | None = None) -> int:
    ts = pd.Timestamp(time.time() if now is None else now, unit="s", tz="UTC").tz_convert(tz).tz_localize(None)
    return int((ts - td.EPOCH) // pd.Timedelta(seconds=1))


def log_returns(closes) -> np.ndarray:
    c = np.asarray(closes, dtype=float)
    if len(c) < 2:
        return np.array([], dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        r = np.diff(np.log(c))
    return r


def realized_vol(closes, window: int, periods_per_year: int = PPY_DEFAULT) -> Optional[float]:
    """Volatilidad realizada anualizada (%) de las últimas `window` sesiones:
    std muestral (ddof=1) de los rendimientos log × √periods_per_year × 100."""
    r = log_returns(closes)
    r = r[np.isfinite(r)]
    if len(r) < window or window < 2:
        return None
    return float(np.std(r[-window:], ddof=1) * math.sqrt(periods_per_year) * 100.0)


def percentile_rank(values, current: float) -> Optional[float]:
    """% de observaciones ≤ current (0–100)."""
    v = np.asarray(values, dtype=float)
    v = v[np.isfinite(v)]
    if not len(v) or current is None or not math.isfinite(current):
        return None
    return float((v <= current).sum() / len(v) * 100.0)


def range_52w(daily: pd.DataFrame, last: float | None = None) -> Optional[dict]:
    """Máximo/mínimo de 52 semanas (calendario: 364 días hasta la última vela),
    posición del último precio en el rango y percentil de los cierres."""
    if daily is None or not len(daily):
        return None
    t_last = int(daily["time"].iloc[-1])
    win = daily[daily["time"] >= t_last - 364 * DAY]
    if len(win) < 2:
        return None
    hi = float(win[["high", "close"]].to_numpy().max())
    lo = float(win[["low", "close"]].to_numpy().min())
    px = float(win["close"].iloc[-1]) if last is None else float(last)
    hi, lo = max(hi, px), min(lo, px)
    pos = (px - lo) / (hi - lo) * 100.0 if hi > lo else None
    return {"high": hi, "low": lo, "position_pct": pos,
            "percentile": percentile_rank(win["close"].to_numpy(), px), "sessions": int(len(win)),
            "from": int(win["time"].iloc[0]), "to": t_last}


def close_on_or_before(daily: pd.DataFrame, t_wall: int) -> Optional[float]:
    sub = daily[daily["time"] <= t_wall]
    return float(sub["close"].iloc[-1]) if len(sub) else None


def period_returns(daily: pd.DataFrame, last: float | None = None) -> dict:
    """Rendimiento (%) 1D / 1S / 1M / YTD frente al cierre diario de referencia.
    · 1D: frente al cierre de la sesión anterior a la última vela diaria.
    · 1S / 1M: frente al último cierre con fecha ≤ (fecha de la última vela − 7 días / − 1 mes).
    · YTD: frente al último cierre del año anterior."""
    out = {"1D": None, "1W": None, "1M": None, "YTD": None}
    if daily is None or len(daily) < 2:
        return out
    t_last = int(daily["time"].iloc[-1])
    px = float(daily["close"].iloc[-1]) if last is None else float(last)
    d_last = pd.Timestamp(t_last, unit="s")
    refs = {
        "1D": float(daily["close"].iloc[-2]),
        "1W": close_on_or_before(daily, t_last - 7 * DAY),
        "1M": close_on_or_before(daily, int((d_last - pd.DateOffset(months=1)).timestamp())),
        "YTD": close_on_or_before(daily, int(pd.Timestamp(year=d_last.year, month=1, day=1).timestamp()) - 1),
    }
    for k, ref in refs.items():
        if ref:
            out[k] = (px / ref - 1.0) * 100.0
    return out


def transform(levels: pd.Series, kind: str) -> pd.Series:
    """Niveles → rendimientos. 'log' = ln(Pt/Pt−1); 'bp' = (yt − yt−1)·100."""
    if kind == "bp":
        return levels.diff() * 100.0
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.log(levels).diff()


def pair_returns(a: pd.Series, b: pd.Series, kind_a: str, kind_b: str, max_gap: int) -> pd.DataFrame:
    """Alinea dos series de NIVELES (índice = tiempo en s) por intersección
    exacta de marcas de tiempo, sin rellenar, y devuelve los rendimientos de
    ambas sobre las observaciones comunes. Se descarta el rendimiento cuyo
    salto entre observaciones comunes supera `max_gap` segundos."""
    j = pd.concat({"a": a, "b": b}, axis=1, join="inner").dropna().sort_index()
    if len(j) < 2:
        return pd.DataFrame(columns=["a", "b"])
    gap = pd.Series(j.index, index=j.index).diff()
    ra, rb = transform(j["a"], kind_a), transform(j["b"], kind_b)
    out = pd.DataFrame({"a": ra, "b": rb})
    out = out[(gap > 0) & (gap <= max_gap)]
    return out[np.isfinite(out.to_numpy()).all(axis=1)]


def _rank(x: np.ndarray) -> np.ndarray:
    return pd.Series(x).rank(method="average").to_numpy(dtype=float)


def correlation(x, y, method: str = "pearson") -> Optional[float]:
    """Pearson (sobre los valores) o Spearman (Pearson de los rangos medios)."""
    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    if len(x) != len(y) or len(x) < 3:
        return None
    if method == "spearman":
        x, y = _rank(x), _rank(y)
    sx, sy = x.std(), y.std()
    if not (sx > 0 and sy > 0):
        return None                       # serie constante: no definida
    r = float(np.mean((x - x.mean()) * (y - y.mean())) / (sx * sy))
    return max(-1.0, min(1.0, r))


@dataclass
class Leg:
    """Serie de niveles para correlar: valores indexados por tiempo (s) y cómo
    se convierten en rendimientos ('log' precio, 'bp' rendimiento de bono)."""
    levels: pd.Series
    kind: str
    nature: str                           # 'intraday' | 'daily' | 'official_daily'


def corr_matrix(legs: dict[str, Leg], window: int, method: str, max_gap: int) -> dict:
    """Matriz por pares: cada celda usa SUS observaciones comunes (las últimas
    `window`). Devuelve {symbols, matrix, n, from, to} (None = no calculable)."""
    syms = list(legs)
    k = len(syms)
    mat = [[None] * k for _ in range(k)]
    nobs = [[0] * k for _ in range(k)]
    t0 = [[None] * k for _ in range(k)]
    t1 = [[None] * k for _ in range(k)]
    for i in range(k):
        for j in range(i, k):
            a, b = legs[syms[i]], legs[syms[j]]
            pr = pair_returns(a.levels, b.levels, a.kind, b.kind, max_gap).tail(window)
            n = int(len(pr))
            r = 1.0 if (i == j and n >= MIN_OBS) else (
                correlation(pr["a"].to_numpy(), pr["b"].to_numpy(), method) if n >= MIN_OBS else None)
            for (p, q) in ((i, j), (j, i)):
                mat[p][q] = r
                nobs[p][q] = n
                t0[p][q] = int(pr.index[0]) if n else None
                t1[p][q] = int(pr.index[-1]) if n else None
    return {"symbols": syms, "matrix": mat, "n": nobs, "from": t0, "to": t1}


def rolling_corr(a: Leg, b: Leg, window: int, max_gap: int, keep_from: int | None = None) -> list[dict]:
    """Correlación móvil de Pearson (ventana de `window` rendimientos comunes)."""
    pr = pair_returns(a.levels, b.levels, a.kind, b.kind, max_gap)
    if len(pr) < window:
        return []
    rc = pr["a"].rolling(window).corr(pr["b"]).dropna()
    if keep_from is not None:
        rc = rc[rc.index >= keep_from]
    return [{"time": int(t), "value": round(float(v), 4)} for t, v in rc.items() if math.isfinite(v)]


def hourly_levels(bars30: pd.DataFrame, now_wall: int | None = None) -> pd.Series:
    """Velas de 30 min → precio observado a cada HORA EN PUNTO (cierre de la vela
    que termina a esa hora). Mismos instantes para todos los mercados, aunque
    unos abran a las :30 (índices) y otros a las :00 (futuros, cripto).
    Se excluye la vela aún sin cerrar."""
    if bars30 is None or not len(bars30):
        return pd.Series(dtype=float)
    end = bars30["time"].astype("int64") + 1800
    s = pd.Series(bars30["close"].to_numpy(dtype=float), index=end.to_numpy())
    s = s[(s.index % HOUR) == 0]
    if now_wall is not None:
        s = s[s.index <= now_wall]
    return s[~s.index.duplicated(keep="last")].sort_index()


def daily_levels(daily: pd.DataFrame) -> pd.Series:
    if daily is None or not len(daily):
        return pd.Series(dtype=float)
    s = pd.Series(daily["close"].to_numpy(dtype=float), index=daily["time"].astype("int64").to_numpy())
    return s[~s.index.duplicated(keep="last")].sort_index()


def official_levels(df: pd.DataFrame, tenor: str) -> pd.Series:
    """Serie oficial del Tesoro → índice = fecha a las 00:00 (alineable con las velas diarias)."""
    if df is None or tenor not in df.columns:
        return pd.Series(dtype=float)
    s = df[tenor].dropna()
    return pd.Series(s.to_numpy(dtype=float), index=[treasury.date_wall(d) for d in s.index]).sort_index()


def series_points(s: pd.Series, nd: int = 6) -> list[dict]:
    return [{"time": int(t), "value": round(float(v), nd)} for t, v in s.items() if math.isfinite(v)]


# ════════════════════════════════════════════════════════════════════════════
# Acceso a datos (capa del terminal)
# ════════════════════════════════════════════════════════════════════════════
def instrument(sym: str) -> Optional[td.Inst]:
    """Catálogo del terminal primero; si no está, entrada local EXTRA; si no, None."""
    try:
        return td.resolve(sym, allow_plain=False)
    except td.UnknownSymbol:
        return EXTRA.get(sym)


def bars(sym: str, tf_key: str) -> tuple[pd.DataFrame, td.Inst]:
    """Velas (DataFrame [time, open, high, low, close, volume]) por la capa del terminal."""
    inst = instrument(sym)
    if inst is None:
        raise td.UnknownSymbol(sym)
    if inst.symbol in td.CATALOG:
        resp = td.get_bars(inst.symbol, tf_key)
        df = pd.DataFrame(resp["bars"], columns=td.COLS)
    else:
        # Fuera del catálogo: misma caché y misma descarga única del terminal.
        tf = td.parse_tf(tf_key)
        base, *_ = td._base(inst, tf)
        df = td.apply_tf(base, tf, inst).iloc[-td.max_bars():]
    if not len(df):
        raise td.NoData(sym)
    return df.reset_index(drop=True), inst


def _try(fn: Callable, *a):
    try:
        return fn(*a)
    except Exception as e:  # noqa: BLE001 — el detalle se queda en el log
        log.info("market-light %s%s: %s", getattr(fn, "__name__", "fn"), a, type(e).__name__)
        return None


def _parallel(jobs: dict[str, Callable[[], object]]) -> dict[str, object]:
    """Ejecuta descargas independientes en paralelo; un fallo → None en su clave."""
    if not jobs:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as ex:
        futs = {k: ex.submit(_try, f) for k, f in jobs.items()}
        return {k: f.result() for k, f in futs.items()}


def _info(sym: str) -> dict:
    t, note = INSTRUMENT_INFO.get(sym, (None, None))
    return {"instrument_type": t, "instrument_note": note} if t else {}


def closed_sessions(daily: pd.DataFrame, tz: str) -> pd.DataFrame:
    """Quita la vela diaria de HOY (hora del mercado): aún se está formando y su
    «cierre» es el último precio, no un cierre. Conservador: tras el cierre de la
    sesión también se omite hasta el día siguiente."""
    if daily is None or not len(daily):
        return daily
    today = (wall_now(tz) // DAY) * DAY
    return daily[daily["time"].astype("int64") < today]


def unavailable(sym: str, reason: str) -> dict:
    return {"symbol": sym, "name": NAMES.get(sym, sym), "available": False, "reason": reason}


def quote_block(sym: str, intraday: pd.DataFrame, inst: td.Inst) -> Optional[dict]:
    """Último precio y variación del día a partir de las velas de 15 min (misma
    regla que las cotizaciones del terminal: día = fecha en el reloj del mercado,
    cambio = último − último cierre del día anterior con datos)."""
    if intraday is None or not len(intraday):
        return None
    raw = intraday.rename(columns={"time": "ts"}).copy()
    raw["ts"] = pd.to_datetime(raw["ts"], unit="s")
    q = td.quote_from_intraday(inst, raw, time.time())
    if not q:
        return None
    t_last = int(intraday["time"].iloc[-1])
    return {"last": num(q["last"]), "change": num(q["change"]), "change_pct": num(q["change_pct"]),
            "high": num(q["high"]), "low": num(q["low"]),
            "volume": num(q["volume"]) if inst.has_volume else None,
            "asof": wall_to_epoch(t_last, inst.tz), "bar_time": t_last}


def recent_sessions(df: pd.DataFrame, sessions: int = 3) -> pd.DataFrame:
    """Velas de las últimas `sessions` fechas con datos (hora de pared)."""
    if df is None or not len(df):
        return df
    day = df["time"].astype("int64") // DAY
    keep = sorted(day.unique())[-sessions:]
    return df[day.isin(keep)]


def asset(sym: str, ppy: int = PPY_DEFAULT, history_days: int = 400, sessions: int = 3) -> dict:
    """Bloque completo de un activo: cotización, rendimientos por periodo,
    volatilidad realizada, contexto de 52 semanas, intradía y diario."""
    inst = instrument(sym)
    if inst is None:
        return unavailable(sym, "No disponible en el catálogo de datos.")
    got = _parallel({"i": lambda: bars(sym, "15m")[0], "d": lambda: bars(sym, "1D")[0]})
    intra, daily = got["i"], got["d"]
    if intra is None and daily is None:
        return unavailable(sym, "Sin datos ahora mismo.")
    q = quote_block(sym, intra, inst) if intra is not None else None
    last = q["last"] if q else (float(daily["close"].iloc[-1]) if daily is not None else None)
    out = {"symbol": sym, "name": NAMES.get(sym, inst.name), "available": True,
           "decimals": inst.decimals, "tz": inst.tz, "quote": q,
           "nature": "intraday" if q else "daily", **_info(sym)}
    if daily is not None and len(daily):
        closes = closed_sessions(daily, inst.tz)["close"].to_numpy(dtype=float)
        out["returns"] = {k: num(v, 4) for k, v in period_returns(daily, last).items()}
        if q and q["change_pct"] is not None:
            # Una sola «variación diaria» en todo el panel (y la misma que el
            # terminal): la de la cotización intradía.
            out["returns"]["1D"] = num(q["change_pct"], 4)
        out["vol"] = {f"{w}D": num(realized_vol(closes, w, ppy), 4) for w in VOL_WINDOWS}
        out["vol_def"] = {"windows": list(VOL_WINDOWS), "periods_per_year": ppy,
                          "returns": "log", "basis": "cierres diarios de sesiones cerradas (sin la de hoy)"}
        out["range52w"] = range_52w(daily, last)
        t_last = int(daily["time"].iloc[-1])
        hist = daily[daily["time"] >= t_last - history_days * DAY]
        out["daily"] = series_points(pd.Series(hist["close"].to_numpy(dtype=float),
                                               index=hist["time"].astype("int64").to_numpy()))
        out["daily_asof"] = wall_to_epoch(t_last, inst.tz)
        if q is None:
            out["quote"] = {"last": last, "change": None, "change_pct": num(out["returns"]["1D"]),
                            "high": None, "low": None, "volume": None,
                            "asof": out["daily_asof"], "bar_time": t_last}
    if intra is not None and len(intra):
        rs = recent_sessions(intra, sessions)
        out["intraday"] = series_points(pd.Series(rs["close"].to_numpy(dtype=float),
                                                  index=rs["time"].astype("int64").to_numpy()))
        out["intraday_tf"] = "15m"
    return out


# ════════════════════════════════════════════════════════════════════════════
# Paneles
# ════════════════════════════════════════════════════════════════════════════
def _treasury() -> Optional[dict]:
    return _try(treasury.load)


def _tenor_block(df: pd.DataFrame, tenor: str) -> Optional[dict]:
    if tenor not in df.columns:
        return None
    s = df[tenor].dropna()
    if not len(s):
        return None
    d = pd.Timestamp(s.index[-1])
    return {"tenor": tenor, "label": treasury.TENORS[tenor][0], "yield": num(s.iloc[-1]),
            "date": d.strftime("%Y-%m-%d"), "asof": treasury.date_asof(d),
            "change_bp": {"1D": treasury.change_bp(s, 1),
                          "1W": treasury.change_bp_since(s, pd.DateOffset(weeks=1)),
                          "1M": treasury.change_bp_since(s, pd.DateOffset(months=1)),
                          "1Y": treasury.change_bp_since(s, pd.DateOffset(years=1))}}


def _spread_block(df: pd.DataFrame, long: str, short: str, keep_days: int) -> Optional[dict]:
    sp = treasury.spread_bp(df, long, short)
    if not len(sp):
        return None
    d = pd.Timestamp(sp.index[-1])
    hist = sp[sp.index >= d - pd.Timedelta(days=keep_days)]
    return {"key": f"{long}-{short}", "label": f"{long} − {short}", "value_bp": num(sp.iloc[-1], 2),
            "change_bp_1d": num(sp.iloc[-1] - sp.iloc[-2], 2) if len(sp) >= 2 else None,
            "date": d.strftime("%Y-%m-%d"), "asof": treasury.date_asof(d),
            "inverted": bool(sp.iloc[-1] < 0),
            "history": [{"time": treasury.date_wall(t), "value": round(float(v), 2)} for t, v in hist.items()]}


def bonds(history_days: int = 730) -> dict:
    """Curva oficial (hoy vs 1S/1M/1A), 2Y/10Y/30Y con variación en pb,
    diferenciales 10Y−2Y y 30Y−10Y, histórico y, aparte, el intradía de
    mercado del 10Y y 30Y (rendimiento %, marcado como intradía)."""
    tr = _treasury()
    out: dict = {"unit": "Rendimiento (%)", "nature": "official_daily",
                 "source": {"name": treasury.SOURCE_NAME, "url": treasury.SOURCE_PAGE},
                 "note": ("Rendimiento del bono (%), no su precio ni un ETF de bonos: cuando el "
                          "rendimiento sube, el precio del bono baja. 1 pb = 0,01 %.")}
    if tr is None:
        out.update(available=False, reason="La fuente oficial no responde ahora mismo.")
    else:
        df = tr["df"]
        last = pd.Timestamp(df.index[-1])
        out.update(available=True, stale=tr["stale"], date=last.strftime("%Y-%m-%d"),
                   asof=treasury.date_asof(last), curves=treasury.compare_curves(df),
                   tenors=[b for t in ("2Y", "10Y", "30Y") if (b := _tenor_block(df, t))],
                   spreads=[b for (lg, sh) in (("10Y", "2Y"), ("30Y", "10Y"))
                            if (b := _spread_block(df, lg, sh, history_days))])
        hist = df[df.index >= last - pd.Timedelta(days=history_days)]
        out["history"] = {t: [{"time": treasury.date_wall(d), "value": float(v)}
                              for d, v in hist[t].dropna().items()]
                          for t in ("2Y", "10Y", "30Y") if t in hist.columns}
    # Intradía de mercado (catálogo del terminal): solo los plazos que existen.
    intra = {}
    got = _parallel({s: (lambda s=s: bars(s, "15m")) for s in ("US10Y", "US30Y")})
    for s in ("US02Y", "US10Y", "US30Y"):
        res = got.get(s)
        if res is None:
            intra[s] = unavailable(s, "Sin serie intradía en el catálogo de datos." if s == "US02Y"
                                   else "Sin datos intradía ahora mismo.")
            continue
        df15, inst = res
        q = quote_block(s, df15, inst)
        if q and q["last"] is not None and not (0 < q["last"] < MAX_YIELD_PCT):
            # La fuente podría cambiar a la escala ×10 (p. ej. 42.5 por 4.25 %):
            # mejor no mostrarlo que mostrar un rendimiento falso.
            intra[s] = unavailable(s, "Escala del rendimiento no reconocida; se omite para no mostrar un dato erróneo.")
            continue
        rs = recent_sessions(df15, 2)
        intra[s] = {"symbol": s, "name": NAMES[s], "available": True, "nature": "intraday",
                    "unit": "Rendimiento (%)", "last": q["last"] if q else None,
                    "change_bp": num(q["change"] * 100.0, 2) if q and q["change"] is not None else None,
                    "asof": q["asof"] if q else None, "tf": "15m",
                    "series": series_points(pd.Series(rs["close"].to_numpy(dtype=float),
                                                      index=rs["time"].astype("int64").to_numpy()))}
    out["intraday"] = intra
    return out


def _daily_leg(sym: str, tr_df: Optional[pd.DataFrame]) -> Optional[Leg]:
    if sym in YIELD_SYMBOLS:
        s = official_levels(tr_df, YIELD_SYMBOLS[sym]) if tr_df is not None else pd.Series(dtype=float)
        return Leg(s, "bp", "official_daily") if len(s) else None
    res = _try(bars, sym, "1D")
    return Leg(daily_levels(closed_sessions(res[0], res[1].tz)), "log", "daily") if res else None


def _hourly_leg(sym: str) -> Optional[Leg]:
    inst = instrument(sym)
    if inst is None or (sym in YIELD_SYMBOLS and inst.symbol not in td.CATALOG):
        return None                       # p. ej. US02Y: sin intradía en el catálogo
    res = _try(bars, sym, "30m")
    if not res:
        return None
    df, inst = res
    s = hourly_levels(df, wall_now(inst.tz))
    return Leg(s, "bp" if sym in YIELD_SYMBOLS else "log", "intraday") if len(s) else None


def legs_for(symbols: tuple[str, ...], tf: str) -> tuple[dict[str, Leg], dict[str, str]]:
    """Series de niveles para la matriz. Devuelve (legs, excluidos → motivo)."""
    tr_df = None
    if tf == "1D" and any(s in YIELD_SYMBOLS for s in symbols):
        tr = _treasury()
        tr_df = tr["df"] if tr else None
    fn = (lambda s: _daily_leg(s, tr_df)) if tf == "1D" else _hourly_leg
    got = _parallel({s: (lambda s=s: fn(s)) for s in symbols})
    legs, missing = {}, {}
    for s in symbols:
        leg = got.get(s)
        if leg is None or not len(leg.levels):
            if tf == "1h" and s == "US02Y":
                missing[s] = "Sin serie intradía del 2 años en el catálogo (solo diario oficial)."
            elif instrument(s) is None and s not in YIELD_SYMBOLS:
                missing[s] = "No disponible en el catálogo de datos."
            else:
                missing[s] = "Sin datos ahora mismo."
        else:
            legs[s] = leg
    return legs, missing


def parse_corr_params(window, tf, method, symbols: str | None) -> tuple[int, str, str, tuple[str, ...]]:
    try:
        w = int(window)
    except (TypeError, ValueError):
        raise ValueError("Ventana no válida. Usa 20, 60, 120 o 250.") from None
    if w not in CORR_WINDOWS:
        raise ValueError("Ventana no válida. Usa 20, 60, 120 o 250.")
    tf = str(tf or "").strip()
    if tf.lower() == "1d":
        tf = "1D"
    if tf not in CORR_TFS:
        raise ValueError("Temporalidad no válida. Usa 1h o 1D.")
    m = str(method or "").strip().lower()
    if m not in CORR_METHODS:
        raise ValueError("Método no válido. Usa pearson o spearman.")
    if symbols:
        syms = tuple(dict.fromkeys(s.strip().upper() for s in symbols.split(",") if s.strip()))
        bad = [s for s in syms if s not in CORR_ALLOWED]
        if bad or len(syms) < 2:
            raise ValueError(f"Símbolos no válidos. Elige al menos 2 de: {', '.join(CORR_ALLOWED)}.")
        syms = tuple(s for s in CORR_ALLOWED if s in syms)   # A,B y B,A → misma clave
    else:
        syms = CORR_SYMBOLS
    return w, tf, m, syms


def correlations(window: int = 60, tf: str = "1D", method: str = "pearson",
                 symbols: tuple[str, ...] = CORR_SYMBOLS) -> dict:
    legs, missing = legs_for(symbols, tf)
    max_gap = HOUR if tf == "1h" else DAILY_MAX_GAP
    res = corr_matrix(legs, window, method, max_gap)
    last_t = max((int(l.levels.index[-1]) for l in legs.values() if len(l.levels)), default=None)
    return {
        "window": window, "tf": tf, "method": method, **res,
        "excluded": [{"symbol": s, "name": NAMES.get(s, s), "reason": r} for s, r in missing.items()],
        "legs": {s: {"name": NAMES.get(s, s), "kind": l.kind, "nature": l.nature,
                     "returns": "cambio en pb" if l.kind == "bp" else "rendimiento log"}
                 for s, l in legs.items()},
        "last_time": last_t,
        "min_obs": MIN_OBS,
        "alignment": ("Intersección exacta de marcas de tiempo por pares, sin rellenar huecos; "
                      + ("observaciones a cada hora en punto (cierre de la vela de 30 min), "
                         "solo saltos de 1 h." if tf == "1h" else
                         "cierres diarios por fecha de sesión (solo sesiones cerradas), saltos de hasta "
                         "6 días. Cada mercado cierra a una hora distinta (índices 16:00 NY, futuros al "
                         "liquidar, Tesoro ~15:30 NY, cripto 00:00 UTC): entre clases de activo la "
                         "correlación diaria tiende a subestimarse; para eso usa 1h.")),
        "disclaimer": "Correlación ≠ causalidad. Mide co-movimiento pasado, no predice.",
    }


def gold(roll_window: int = 60, keep_days: int = 400) -> dict:
    """Oro: bloque del activo + relación con el DXY y el 10Y (correlación móvil
    de rendimientos diarios: log para oro/DXY, cambios en pb para el 10Y oficial)."""
    a = asset("XAUUSD")
    rel: dict = {"window": roll_window, "tf": "1D", "method": "pearson", "series": {}, "now": {}}
    if a.get("available"):
        legs, missing = legs_for(("XAUUSD", "DXY", "US10Y"), "1D")
        g = legs.get("XAUUSD")
        if g is not None:
            keep_from = int(g.levels.index[-1]) - keep_days * DAY
            for other in ("DXY", "US10Y"):
                o = legs.get(other)
                if o is None:
                    rel["series"][other] = None
                    continue
                rel["series"][other] = rolling_corr(g, o, roll_window, DAILY_MAX_GAP, keep_from)
                pr = pair_returns(g.levels, o.levels, g.kind, o.kind, DAILY_MAX_GAP)
                rel["now"][other] = {
                    str(w): {"r": num(correlation(pr["a"].tail(w), pr["b"].tail(w)), 4) if len(pr) >= max(w, MIN_OBS) else None,
                             "n": int(min(len(pr), w))}
                    for w in (20, 60, 120)}
        rel["excluded"] = [{"symbol": s, "reason": r} for s, r in missing.items()]
        rel["legs"] = {"XAUUSD": "rendimiento log (cierre diario)",
                       "DXY": "rendimiento log (cierre diario)",
                       "US10Y": "cambio diario en pb (Tesoro, oficial)"}
    a["relations"] = rel
    return a


def oil() -> dict:
    got = _parallel({"WTI": lambda: asset("WTI"), "BRENT": lambda: asset("BRENT")})
    wti = got["WTI"] or unavailable("WTI", "Sin datos ahora mismo.")
    brent = got["BRENT"] or unavailable("BRENT", "Sin datos ahora mismo.")
    spread = None
    if wti.get("available") and brent.get("available"):
        sw = pd.Series({p["time"]: p["value"] for p in wti.get("daily", [])})
        sb = pd.Series({p["time"]: p["value"] for p in brent.get("daily", [])})
        j = pd.concat({"b": sb, "w": sw}, axis=1, join="inner").dropna()
        qb, qw = brent.get("quote") or {}, wti.get("quote") or {}
        now_v = (qb["last"] - qw["last"]) if qb.get("last") is not None and qw.get("last") is not None else None
        # El diferencial es tan reciente como el MÁS ANTIGUO de los dos precios.
        asofs = [x for x in (qb.get("asof"), qw.get("asof")) if x]
        spread = {"label": "Brent − WTI", "unit": "USD/barril", "value": num(now_v, 4),
                  "asof": min(asofs) if asofs else None,
                  "history": [{"time": int(t), "value": round(float(r.b - r.w), 4)} for t, r in j.iterrows()],
                  "note": ("Diferencial por fecha de sesión (intersección; sin rellenar) entre los "
                           "primeros vencimientos de cada futuro, que no tienen por qué ser el mismo "
                           "mes: en los días de cambio de contrato el diferencial salta.")}
    return {"WTI": wti, "BRENT": brent, "spread": spread}


def indices() -> dict:
    got = _parallel({s: (lambda s=s: asset(s)) for s in ("NAS100", "US30", "SPX500")})
    return {"items": [got[s] or unavailable(s, "Sin datos ahora mismo.") for s in ("NAS100", "US30", "SPX500")]}


def crypto() -> dict:
    return {"BTCUSD": asset("BTCUSD", ppy=PPY_CRYPTO)}


OVERVIEW_ASSETS = ("XAUUSD", "WTI", "BRENT", "NAS100", "US30", "SPX500", "BTCUSD", "DXY")


def _tile(sym: str) -> dict:
    inst = instrument(sym)
    if inst is None:
        return unavailable(sym, "No disponible en el catálogo de datos.")
    res = _try(bars, sym, "15m")
    if res is None:
        return unavailable(sym, "Sin datos ahora mismo.")
    df, inst = res
    q = quote_block(sym, df, inst)
    if q is None:
        return unavailable(sym, "Sin datos ahora mismo.")
    rs = recent_sessions(df, 1)
    return {"symbol": sym, "name": NAMES.get(sym, inst.name), "available": True, "nature": "intraday",
            "decimals": inst.decimals, "unit": "precio", **_info(sym),
            **{k: q[k] for k in ("last", "change", "change_pct", "asof")},
            "spark": [round(float(v), 6) for v in rs["close"].to_numpy(dtype=float)][-120:]}


def overview() -> dict:
    got = _parallel({s: (lambda s=s: _tile(s)) for s in OVERVIEW_ASSETS})
    tiles = [got[s] or unavailable(s, "Sin datos ahora mismo.") for s in OVERVIEW_ASSETS]
    tr = _treasury()
    yields = []
    if tr is not None:
        df = tr["df"]
        for sym, ten in (("US02Y", "2Y"), ("US10Y", "10Y"), ("US30Y", "30Y")):
            b = _tenor_block(df, ten)
            if b:
                s = df[ten].dropna().tail(30)
                yields.append({"symbol": sym, "name": NAMES[sym], "available": True, "nature": "official_daily",
                               "unit": "Rendimiento (%)", "last": b["yield"], "change_bp": b["change_bp"]["1D"],
                               "date": b["date"], "asof": b["asof"],
                               "spark": [round(float(v), 4) for v in s.to_numpy()]})
        sp = _spread_block(df, "10Y", "2Y", 45)
        if sp:
            yields.append({"symbol": "10Y-2Y", "name": "Diferencial 10Y − 2Y", "available": True,
                           "nature": "official_daily", "unit": "pb", "last": sp["value_bp"],
                           "change_bp": sp["change_bp_1d"], "date": sp["date"], "asof": sp["asof"],
                           "spark": [p["value"] for p in sp["history"][-30:]]})
    else:
        yields.append(unavailable("US10Y", "La fuente oficial no responde ahora mismo."))
    return {"tiles": tiles, "yields": yields,
            "source_bonds": {"name": treasury.SOURCE_NAME, "url": treasury.SOURCE_PAGE}}
