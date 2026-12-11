"""ProfitLab Quant — FastAPI backend.

Serves the gamma/beta analytics from `profitlab/` as JSON so a static
frontend (hosted on SiteGround at /quantsistem) can render it. The
Polygon/Massive API key lives here, server-side, never in the browser.

Run locally:
    uvicorn api.main:app --reload --port 8000

Deploy (Render): start command
    uvicorn api.main:app --host 0.0.0.0 --port $PORT

Env vars the server reads (set these in Render → Environment):
    PROFITLAB_VENDOR   polygon | yfinance | polygon_mcp   (default yfinance)
    POLYGON_API_KEY    your Massive/Polygon REST key
    POLYGON_BASE_URL   https://api.massive.com  (default)
    ALLOWED_ORIGINS    comma-separated, e.g. https://profitlab-academy.com
"""

from __future__ import annotations

import contextvars
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import Depends  # noqa: E402

from profitlab import exposures, metrics, regime, iv as ivmod, market  # noqa: E402
from profitlab import data as pdata  # noqa: E402
from profitlab.data import gexbot as gexbotmod  # noqa: E402  — GexBot Classic API
from profitlab import dataquality  # noqa: E402
from profitlab import volume_profile as vpmod  # noqa: E402
from profitlab import realized_vol as rvol  # noqa: E402  — Volatility Drift
from profitlab import premium_drift  # noqa: E402  — Net Drift
from profitlab import instruments  # noqa: E402
from profitlab import timeutil  # noqa: E402  — hora NY, cierre 16:00, T intradía
from profitlab import quotes as quotesmod  # noqa: E402  — watchlist del Terminal

from .aula import require_access  # noqa: E402  — access via the Aula Virtual
from .safety import public_meta, safe_err, white_label  # noqa: E402  — errores sin credenciales ni proveedor
from . import hardening  # noqa: E402  — E10: límite de peticiones, ticker válido, cabeceras

# Versión de la metodología de cálculo. Se devuelve en `meta` de cada respuesta
# para que web/iOS/Android puedan verificar que usan el mismo motor.
CALC_VERSION = "2026.12.11-f2"
MARKET_TZ = "America/New_York"
RTH_START, RTH_END = 9 * 60 + 30, 16 * 60   # sesión regular NYSE/Nasdaq (min. del día, hora NY)


def _use_vendor_greeks() -> bool:
    """Use the vendor's own greeks (Polygon's gamma/delta) instead of our
    Black-Scholes recompute. Toggle with PROFITLAB_USE_VENDOR_GREEKS=1."""
    return os.environ.get("PROFITLAB_USE_VENDOR_GREEKS", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _ctx(spot: float, asof=None, dex_convention: str | None = None) -> "exposures.ChainContext":
    return exposures.ChainContext(
        spot=spot,
        asof=asof if asof is not None else timeutil.now_utc(),
        use_vendor_greeks=_use_vendor_greeks(),
        dex_convention=dex_convention or exposures.DEFAULT_DEX_CONVENTION,
    )


def _dex_convention(value: str | None) -> str:
    if not isinstance(value, str):      # llamada directa (tests): default = Query(...)
        value = None
    v = (value or exposures.DEFAULT_DEX_CONVENTION).strip().lower()
    return v if v in exposures.DEX_CONVENTIONS else exposures.DEFAULT_DEX_CONVENTION


def _meta_dex(conv: str) -> None:
    """Declara en `meta` qué convención de DEX se usó (nunca implícita)."""
    m = _META.get()
    if m is not None:
        m["dex_convention"] = conv
        m["dex_convention_desc"] = exposures.DEX_CONVENTIONS[conv]
        if conv == "dealer":
            _meta_estimated("dex_dealer_sign", exposures.DEX_CONVENTIONS[conv])

app = FastAPI(title="ProfitLab Quant API", version="1.0",
              # E10: sin documentación pública en producción (PROFITLAB_DOCS=1 la activa).
              docs_url="/docs" if hardening.docs_enabled() else None,
              redoc_url="/redoc" if hardening.docs_enabled() else None,
              openapi_url="/openapi.json" if hardening.docs_enabled() else None)
# Compresión de las respuestas JSON (≥ 1 KB). Respeta las que ya vienen
# comprimidas (las velas del terminal se comprimen una vez y se reutilizan) y
# no toca el stream (text/event-stream). Va la PRIMERA (la más interna): los
# BaseHTTPMiddleware de abajo trocean el cuerpo y GZip ya no vería su tamaño.
from fastapi.middleware.gzip import GZipMiddleware  # noqa: E402
app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)
# Se añaden ANTES que CORS: así CORS queda por fuera y también un 429 lleva sus cabeceras.
app.add_middleware(hardening.SecurityHeadersMiddleware)
# El Trading Terminal (/api/terminal/) lleva su propio límite por usuario (api/terminal.py).
app.add_middleware(hardening.RateLimitMiddleware, limiter=hardening.limiter_from_env(),
                   skip_prefixes=("/api/terminal/",))

# CORS: allow any origin by default. This is safe here because every data
# endpoint is protected by the Aula Bearer token (no cookies, so no CSRF
# surface), and it removes a whole class of "No Access-Control-Allow-Origin"
# failures from www/non-www or env typos. Lock it down by setting
# ALLOWED_ORIGINS to a comma-separated list if you ever want to.
_allowed = os.environ.get("ALLOWED_ORIGINS", "*").strip()
if _allowed in ("", "*"):
    _cors = dict(allow_origins=["*"])
else:
    _cors = dict(allow_origins=[o.strip() for o in _allowed.split(",") if o.strip()],
                 allow_origin_regex=os.environ.get("ALLOWED_ORIGIN_REGEX"))
app.add_middleware(
    CORSMiddleware,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    # El navegador recuerda el preflight 24 h (antes uno por URL y sondeo) y la
    # app puede leer ETag/X-Asof (sondeo incremental y frescura en el 304).
    max_age=86400,
    expose_headers=["ETag", "X-Asof"],
    **_cors,
)


# Every market-data endpoint requires a valid Aula session with active quant
# access (granted by a coupon or a payment — enforced by the Aula API).
GATED = [Depends(require_access), Depends(hardening.valid_ticker)]

# Trading Terminal (gratuito para usuarios registrados): velas, búsqueda,
# cotizaciones y catálogo. Auth con scope 'terminal' o 'quant'.
from .terminal import router as terminal_router  # noqa: E402
from .terminal import service_router as terminal_service_router  # noqa: E402
app.include_router(terminal_router)
# Instantánea para el cron de alertas del Aula (scope 'terminal_alerts', solo servicio).
app.include_router(terminal_service_router)
# Market Data Light (/terminal/mercado): bonos oficiales, oro, petróleo, índices,
# BTC y correlaciones. Mismo auth que el terminal (scope 'terminal' o 'quant').
from .market_light import router as market_light_router  # noqa: E402
app.include_router(market_light_router)
# Backtesting del Trading Terminal (motor propio, estrategias declarativas).
# Mismo auth que el terminal; límites propios por usuario (api/backtest.py).
from .backtest import router as backtest_router  # noqa: E402
app.include_router(backtest_router)


# ── tiny in-memory TTL cache (keeps Polygon calls light) ─────────────────────
_CACHE: dict[str, tuple[float, object]] = {}
# Short TTL so prices/levels stay close to live (auto-refresh in the frontend
# re-fetches on this cadence). It's a SHARED server cache — one vendor call per
# window per (view·ticker) no matter how many viewers. Raise PROFITLAB_CACHE_TTL
# in Render if you ever need to spare API calls.
_TTL = float(os.environ.get("PROFITLAB_CACHE_TTL", "30"))  # seconds


# ── Metadatos por respuesta ──────────────────────────────────────────────────
# Cada cálculo registra aquí qué datos usó (instrumento, subyacente, spot y su
# origen, barras y su frescura, calidad de la cadena, partes estimadas).
# `_cached` lo adjunta como `meta` a la respuesta: así ningún indicador puede
# devolver un gráfico sin decir de dónde salió y cuándo.
_META: contextvars.ContextVar = contextvars.ContextVar("pl_meta", default=None)


def _meta() -> dict:
    m = _META.get()
    return m if m is not None else {}


def _meta_warn(msg: str) -> None:
    m = _META.get()
    msg = white_label(msg)
    if m is not None and msg not in m.setdefault("warnings", []):
        m["warnings"].append(msg)


def _meta_notice(msg: str) -> None:
    """Aviso informativo (p. ej. «NAS100 se calcula con QQQ»): se muestra, pero no
    degrada `status`. Si fuera warning, todo proxy saldría siempre «con avisos» y
    un dato de verdad viejo quedaría escondido detrás de la misma etiqueta."""
    m = _META.get()
    msg = white_label(msg)
    if m is not None and msg not in m.setdefault("notices", []):
        m["notices"].append(msg)


def _meta_estimated(what: str, method: str) -> None:
    m = _META.get()
    if m is not None:
        m.setdefault("estimated", {})[what] = method


def _cached(key: str, producer):
    now = time.time()
    hit = _CACHE.get(key)
    if hit and now - hit[0] < _TTL:
        value = hit[1]
        if isinstance(value, dict) and isinstance(value.get("meta"), dict):
            value["meta"]["cache_age_s"] = round(now - hit[0], 1)
        return value
    token = _META.set({
        "calc_version": CALC_VERSION,
        "vendor": pdata.vendor_name(),
        "generated_at": pd.Timestamp.now(tz="UTC").isoformat(),
        "timezone": MARKET_TZ,
        # Plan Options Starter de Massive: cotizaciones con 15 min de retraso.
        "data_delay_min": int(os.environ.get("PROFITLAB_DATA_DELAY_MIN", "15")),
        "warnings": [],
        "notices": [],
        "estimated": {},
    })
    try:
        value = producer()
        if isinstance(value, dict):
            meta = dict(_META.get() or {})
            meta["cache_age_s"] = 0.0
            # El estado de datos se resume en una sola palabra para la UI.
            meta["status"] = ("degraded" if meta.get("warnings") else "ok")
            value["meta"] = public_meta(meta)   # marca blanca: sin proveedor ni retraso
    finally:
        _META.reset(token)
    _CACHE[key] = (now, value)
    if len(_CACHE) > _CACHE_MAX:
        _trim_cache(now)
    return value


_CACHE_MAX = int(os.environ.get("PROFITLAB_CACHE_MAX", "1500"))


def _trim_cache(now: float) -> None:
    """Acota la caché: primero lo caducado, luego lo más antiguo."""
    for k in [k for k, (t, _) in _CACHE.items() if now - t >= _TTL]:
        _CACHE.pop(k, None)
    if len(_CACHE) > _CACHE_MAX:
        for k, _ in sorted(_CACHE.items(), key=lambda kv: kv[1][0])[: len(_CACHE) - _CACHE_MAX // 2]:
            _CACHE.pop(k, None)


# ── Carga de opciones común a todas las vistas ───────────────────────────────
@dataclass
class OptCtx:
    inst: "instruments.Instrument"
    underlying: str          # subyacente cuya cadena se usó de verdad
    chain: pd.DataFrame
    spot: float
    spot_source: str
    quality: dict = field(default_factory=dict)


def _third_fridays(today: pd.Timestamp, n: int) -> list[pd.Timestamp]:
    """Vencimientos mensuales estándar (tercer viernes) de los próximos meses."""
    out, m = [], pd.Timestamp(today).normalize().replace(day=1)
    while len(out) < n:
        fri = [d for d in pd.date_range(m, m + pd.offsets.MonthEnd(0)) if d.weekday() == 4][2]
        if fri > today:
            out.append(fri)
        m = m + pd.offsets.MonthBegin(1)
    return out


def _add_monthlies(und: str, chain: pd.DataFrame, n: int, spot: float, strike_pct) -> pd.DataFrame:
    """Añade los `n` vencimientos mensuales posteriores al último de la cadena
    (E6: con vencimientos diarios, 8 vencimientos no llegan a 30 días y la
    estructura temporal / el vencimiento constante a 30 días quedaban vacíos)."""
    last = pd.to_datetime(chain["expiry"]).max()
    parts = [chain]
    for d in _third_fridays(last, n):
        for cand in (d, d - pd.Timedelta(days=1)):          # festivo en viernes → jueves
            try:
                c = pdata.option_chain(und, expiries=[cand.strftime("%Y-%m-%d")], spot=spot, strike_pct=strike_pct)
                if len(c):
                    parts.append(c)
                    break
            except Exception:  # noqa: BLE001 — ese mensual no existe/no tiene datos
                continue
    return pd.concat(parts, ignore_index=True) if len(parts) > 1 else chain


_NO_VENDOR_IV: dict[str, float] = {}     # subyacente → hora en que se vio sin IV del proveedor


def _options(symbol: str, max_expiries: int = 4, strike_pct: float | None = None,
             monthlies: int = 0, need_vendor_iv: bool = False) -> OptCtx:
    """Resuelve el instrumento y carga una cadena VÁLIDA (vencimientos vigentes,
    strikes alrededor del spot, IV presente). Si la del subyacente principal no
    sirve (p. ej. índice sin datos en el plan), prueba el sustituto y lo
    declara en `meta`. Nunca devuelve una cadena vieja o sin IV."""
    inst = instruments.resolve(symbol)
    candidates = [inst.options] + ([inst.fallback] if inst.fallback else [])
    errors = []
    for i, und in enumerate(candidates):
        if (need_vendor_iv and i < len(candidates) - 1
                and time.time() - _NO_VENDOR_IV.get(und, 0) < 3600):
            # Ya se vio hace < 1 h que no trae IV del proveedor: directo al sustituto.
            errors.append(f"{und}: sin IV del proveedor (comprobado hace < 1 h)")
            continue
        try:
            si = pdata.spot_info(und)
            spot = float(si["price"])
            if not np.isfinite(spot) or spot <= 0:
                raise RuntimeError(f"el proveedor no dio un spot válido ({si.get('source')})")
            asof = timeutil.now_utc()
            # Tras las 16:00 NY el vencimiento de hoy ya expiró pero el proveedor
            # aún lo lista: se pide uno más y se descarta el vencido.
            closed = timeutil.after_close_ny(asof)
            chain = pdata.option_chain(und, max_expiries=max_expiries + (1 if closed else 0),
                                       spot=spot, strike_pct=strike_pct)
            expired = timeutil.is_expired(chain["expiry"], asof)
            if expired.any():
                chain = chain[~expired].reset_index(drop=True)
                _meta_warn("Vencimiento de hoy excluido: ya cerró (16:00 NY).")
            if chain.empty:
                raise RuntimeError("la cadena solo tiene vencimientos ya expirados")
            if max_expiries and chain["expiry"].nunique() > max_expiries:
                keep = sorted(chain["expiry"].unique())[:max_expiries]
                chain = chain[chain["expiry"].isin(keep)].reset_index(drop=True)
            if monthlies:
                chain = _add_monthlies(und, chain, monthlies, spot, strike_pct)
            # Spot burdo (strike con más OI o cierre de ayer) → se refina por
            # paridad put-call con la propia cadena cerca del dinero. Así la IV
            # calculada y las griegas no heredan un spot desviado.
            if si.get("source") in ("options_max_oi", "prev_close"):
                ps = ivmod.parity_spot(chain, spot, asof)
                if ps and abs(ps / spot - 1) < 0.15:
                    si = {"price": ps, "source": "options_parity_chain", "estimated": True}
                    spot = ps
            # IV que el proveedor no trae → calculada desde el precio del contrato.
            chain, iv_stats = ivmod.fill_from_quotes(chain, spot, asof)
            # Smile (E6): sin IV del proveedor la IV sale del ÚLTIMO precio de cada
            # contrato (a veces de horas antes) y el smile es ruido. Si hay un
            # sustituto con IV del proveedor (NDX → QQQ), se usa y se declara.
            if need_vendor_iv and i < len(candidates) - 1 and iv_stats.get("vendor_pct", 0) < 20:
                _NO_VENDOR_IV[und] = time.time()
                raise RuntimeError(f"solo {iv_stats.get('vendor_pct', 0)}% de IV del proveedor "
                                   "(el resto, desde el último precio negociado)")
            q = dataquality.assess_chain(chain, spot=spot)
            if chain.attrs.get("iv_missing"):
                q["ok"] = False
                q["issues"] = q.get("issues", []) + ["La fuente no entrega volatilidad implícita."]
            if not q["ok"]:
                raise RuntimeError("; ".join(q.get("issues") or ["cadena no válida"]))
            m = _META.get()
            if m is not None:
                exps = sorted(pd.to_datetime(chain["expiry"]).dt.strftime("%Y-%m-%d").unique())
                m["instrument"] = inst.to_dict()
                m["options_underlying"] = und
                m["options_fallback_used"] = i > 0
                m["spot"] = _clean(spot)
                m["spot_source"] = si.get("source")
                m["spot_estimated"] = bool(si.get("estimated"))
                m["chain"] = {
                    "contracts": int(len(chain)),
                    "expiries": exps,
                    "iv_coverage": q.get("iv_coverage"),
                    "oi_coverage": q.get("oi_coverage"),
                    "iv_imputed_pct": iv_stats.get("median_pct"),
                    "iv_sources": iv_stats,
                    "severity": q.get("severity"),
                }
                for w in q.get("warnings", []):
                    _meta_warn(w)
                if chain.attrs.get("truncated_dropped"):
                    _meta_warn(f"La cadena alcanzó el límite de contratos: se descartó el vencimiento "
                               f"{chain.attrs['truncated_dropped']} (llegó incompleto).")
                if chain.attrs.get("truncated_partial"):
                    _meta_warn("La cadena alcanzó el límite de contratos: el único vencimiento "
                               "recibido puede estar incompleto (exposición subestimada).")
                if i > 0:
                    _meta_warn(f"{inst.options} sin datos válidos ({errors[-1]}); se usa {und}.")
                if si.get("estimated"):
                    _meta_warn(f"Spot de {und} estimado desde opciones ({si.get('source')}), "
                               "no es el precio negociado.")
                if inst.proxy:
                    _meta_notice(inst.note)
            return OptCtx(inst, und, chain, spot, si.get("source", ""), q)
        except Exception as e:  # noqa: BLE001 — se reintenta con el sustituto
            errors.append(f"{und}: {e}")
            continue
    raise RuntimeError("Sin datos de opciones válidos para "
                       f"{inst.symbol}: " + " | ".join(errors))


# Separate long-lived cache for the GexBot hist/eod download (a ~30MB ZIP that
# only changes once per day). Keyed by ticker:category.
_EOD_CACHE: dict[str, tuple[float, object]] = {}
_EOD_TTL = 6 * 3600.0  # 6h


def _cached_eod(key: str, producer):
    now = time.time()
    hit = _EOD_CACHE.get(key)
    if hit and now - hit[0] < _EOD_TTL:
        return hit[1]
    value = producer()
    _EOD_CACHE[key] = (now, value)
    return value


def _clean(x):
    """JSON-safe: NaN/inf → None, numpy scalars → python."""
    try:
        import math
        if x is None:
            return None
        xf = float(x)
        return xf if math.isfinite(xf) else None
    except (TypeError, ValueError):
        return x


# ── endpoints ────────────────────────────────────────────────────────────────
@app.get("/")
def root():
    return {"service": "profitlab-quant", "status": "ok"}


@app.get("/api/health")
def health(probe: str = Query(None, description="obsoleto: usar /api/health/probe/{ticker}")):
    """Liveness pública y mínima. El sondeo del proveedor (que gasta cuota y
    llama a Yahoo) ya NO es público (E10): /api/health/probe/{ticker} con acceso."""
    out = {"ok": True, "calc_version": CALC_VERSION, "ts": time.time()}
    if probe:
        out["probe"] = "Movido a /api/health/probe/{ticker} (requiere acceso)."
    return out


@app.get("/api/health/probe/{ticker}", dependencies=GATED)
def health_probe(ticker: str):
    """Sondeo del proveedor: cadena real, barras, calidad y si trae cotizaciones."""
    probe = ticker
    out = {
        "ok": True,
        "greeks_source": "vendor" if _use_vendor_greeks() else "black_scholes",
        "ts": time.time(),
    }
    if probe:
        t = probe.upper().strip()
        # Diagnóstico sin datos sensibles: qué subyacente se usó, por qué se
        # descartó el principal, origen del spot, fuentes de IV y barras.
        token = _META.set({"warnings": [], "estimated": {}})
        try:
            try:
                bars = _session_bars(t)
                bm = _META.get()
                out["bars"] = {"symbol": bm.get("bars_symbol"),
                               "n": 0 if bars is None else int(len(bars)),
                               "session": bm.get("bars_session"), "last": bm.get("bars_last_ts"),
                               "errors": [white_label(str(x)) for x in bm.get("bars_errors", [])]}
            except Exception as e:  # noqa: BLE001
                out["bars"] = {"error": safe_err(e, 200)}
            try:
                oc = _options(t, max_expiries=2)
                mm = _META.get()
                out["options"] = {k: mm.get(k) for k in ("options_underlying", "options_fallback_used",
                                                          "spot", "spot_source", "spot_estimated", "chain")}
                out["warnings"] = mm.get("warnings", [])
            except Exception as e:  # noqa: BLE001
                out["options"] = {"error": safe_err(e, 300)}
        finally:
            _META.reset(token)
        try:
            oc = _options(t, max_expiries=2)
            chain, spot = oc.chain, oc.spot
            rep = dataquality.assess_chain(chain, spot=spot)
            # crude freshness read: does the chain carry live quotes?
            has_quotes = bool(
                chain is not None and len(chain)
                and (("bid" in chain.columns and chain["bid"].notna().any())
                     or ("last" in chain.columns and chain["last"].notna().any()))
            )
            out["probe"] = {
                "ticker": t, "spot": _clean(spot),
                "feed": "ok" if rep["ok"] else "degraded",
                "has_live_quotes": has_quotes,
                **rep,
            }
        except Exception as e:
            out["probe"] = {"ticker": t, "feed": "error", "error": safe_err(e)}
    return out


def _strike_step(strikes) -> float:
    s = pd.Series(pd.unique(pd.Series(strikes).sort_values()))
    d = s.diff().dropna()
    return float(d.median()) if len(d) else 1.0


def _gamma_payload(ticker: str, window: int) -> dict:
    """Core Gamma & Flow computation shared by /analyze and /chart."""
    oc = _options(ticker)
    chain, spot = oc.chain, oc.spot
    ctx = _ctx(spot)
    health = dataquality.assess_chain(chain, spot=spot, asof=ctx.asof)
    gex = exposures.gex_by_strike(chain, ctx)
    dex = exposures.dex_by_strike(chain, ctx)
    totals = exposures.totals(chain, ctx)
    levels = metrics.key_levels(chain, gex, dex, spot).as_dict()
    _flip, flip_method = metrics.gamma_flip_with_method(gex, spot)
    if flip_method:
        _meta_estimated("gamma_flip", "Gamma flip estimado: " + metrics.GAMMA_FLIP_METHODS[flip_method]
                        + " (interpolado con el spot actual, sin re-valorar la cadena).")
    reg = regime.classify(spot, levels.get("gamma_flip"),
                          total_gex=totals.get("gex"))

    step = _strike_step(gex["strike"])
    lo, hi = spot - window * step, spot + window * step
    g = gex[(gex["strike"] >= lo) & (gex["strike"] <= hi)].sort_values("strike")
    d = dex[(dex["strike"] >= lo) & (dex["strike"] <= hi)].sort_values("strike")

    return {
        "ticker": ticker,
        "greeks_source": "vendor" if ctx.use_vendor_greeks else "black_scholes",
        "health": health,
        "spot": _clean(spot),
        "asof": ctx.asof.isoformat(),
        "levels": {k: _clean(v) for k, v in levels.items()},
        "totals": {k: _clean(v) for k, v in totals.items()},
        "regime": {
            "label": reg.label,
            "reading": reg.reading,
            "g_flip": _clean(reg.g_flip),
            "gap_pct": _clean(reg.gap_pct),
        },
        "strikes": [float(s) for s in g["strike"]],
        "gex": [_clean(v) for v in g["gex"]],
        "dex_strikes": [float(s) for s in d["strike"]],
        "dex": [_clean(v) for v in d["dex"]],
        "cfd": _cfd_safe(oc.inst, oc.underlying),
    }


def _cfd_safe(inst, und: str):
    """D3: el equivalente es un extra; si la referencia falla, los niveles siguen."""
    try:
        return _cfd_equiv(inst, und)
    except Exception as e:  # noqa: BLE001
        _meta_warn(f"Sin equivalente en {inst.symbol}: {safe_err(e, 80)}")
        return None


@app.get("/api/analyze/{ticker}", dependencies=GATED)
def analyze(ticker: str, window: int = Query(20, ge=5, le=60)):
    """Everything the Gamma & Flow view needs for one ticker, as JSON."""
    ticker = ticker.upper().strip()
    try:
        return _cached(f"analyze:{ticker}:{window}",
                       lambda: _gamma_payload(ticker, window))
    except Exception as e:  # surface vendor errors cleanly to the frontend
        raise HTTPException(status_code=502, detail=safe_err(e))


CHART_INTERVALS = {"1m", "2m", "5m", "15m", "30m", "60m", "90m", "1d", "1wk"}
CHART_PERIODS = {"1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y"}


@app.get("/api/chart/{ticker}", dependencies=GATED)
def chart(ticker: str,
          interval: str = Query("1m"),
          period: str = Query("1d"),
          window: int = Query(24, ge=5, le=60)):
    """Intraday OHLC candles + the GEX-by-strike profile and key levels so
    the frontend can draw a pro-style chart with the gamma profile at the
    side. Bars are best-effort (some vendors/plans don't serve intraday
    stock bars); the gamma profile always comes back.

    `interval` y `period` se validan contra una lista cerrada (las demás
    temporalidades — 2m, 3m, 10m, 2h, 4h, semanal… — las agrega la app desde
    estas, ver src/lib/chartEngine.ts)."""
    ticker = ticker.upper().strip()
    interval = interval if isinstance(interval, str) else "1m"
    period = period if isinstance(period, str) else "1d"
    if interval not in CHART_INTERVALS or period not in CHART_PERIODS:
        raise HTTPException(status_code=422, detail=(
            f"interval debe ser uno de {', '.join(sorted(CHART_INTERVALS))} y period uno de "
            f"{', '.join(sorted(CHART_PERIODS))}"))

    def _bars_from(df):
        df = df.dropna(subset=["open", "high", "low", "close"])
        return [
            {
                "t": pd.Timestamp(r.ts).isoformat(),
                "o": _clean(r.open), "h": _clean(r.high),
                "l": _clean(r.low), "c": _clean(r.close),
                "v": _clean(getattr(r, "volume", None)),
            }
            for r in df.itertuples(index=False)
        ]

    def _yf_bars():
        # yfinance serves free (delayed) intraday bars for stocks AND indices
        # (^SPX, ^NDX); used as a fallback so the chart has candles even on an
        # options-only Polygon/Massive plan that can't price stock aggregates.
        from profitlab.data import yfinance as _yf
        return _yf.intraday_bars(ticker, interval=interval, period=period)

    def _yd_bars():
        # Last-resort: Yahoo's v8 endpoint directly (no yfinance dependency), so
        # a broken library build doesn't blank the chart. Best-effort.
        from profitlab.data import yahoo_direct as _yd
        return _yd.intraday_bars(ticker, interval=interval, period=period)

    def _compute():
        payload = _gamma_payload(ticker, window)
        bars = []
        # Velas del MISMO subyacente que los niveles, desde la caché compartida
        # (mejor fuente disponible: Massive si da las de hoy, si no Yahoo).
        und = _meta().get("options_underlying") or ticker
        df = _intraday_bars_fallback(und, interval=interval, period=period)
        if df is not None and len(df):
            bars = _bars_from(_clean_bars(df))
        payload["bars"] = bars
        payload["interval"] = interval
        payload["period"] = period
        return payload

    try:
        return _cached(f"chart:{ticker}:{interval}:{period}:{window}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


@app.get("/api/flow/{ticker}", dependencies=GATED)
def flow(ticker: str, top: int = Query(15, ge=5, le=40)):
    """Big-trade flow by strike: today's traded $ notional (volume × price ×
    100) per level, call vs put, ranked. vol_oi > 1 flags new, aggressive
    positioning (volume above existing open interest)."""
    ticker = ticker.upper().strip()

    def _compute():
        oc = _options(ticker)
        chain, spot = oc.chain, oc.spot
        df = chain.copy()
        # best per-contract price: quote mid, else day close/last
        bid = pd.to_numeric(df.get("bid"), errors="coerce")
        ask = pd.to_numeric(df.get("ask"), errors="coerce")
        mid = (bid + ask) / 2.0
        price = mid.where(mid > 0).fillna(pd.to_numeric(df.get("last"), errors="coerce"))
        df["price"] = price.fillna(0.0)
        df["vol"] = pd.to_numeric(df.get("volume", 0.0), errors="coerce").fillna(0.0)
        df["notional"] = df["vol"] * df["price"] * 100.0
        is_call = df["type"].str.lower() == "call"
        agg = (df.assign(
                    call_vol=np.where(is_call, df["vol"], 0.0),
                    put_vol=np.where(~is_call, df["vol"], 0.0),
                    call_notional=np.where(is_call, df["notional"], 0.0),
                    put_notional=np.where(~is_call, df["notional"], 0.0),
               ).groupby("strike", as_index=False)
                .agg(call_vol=("call_vol", "sum"), put_vol=("put_vol", "sum"),
                     call_notional=("call_notional", "sum"), put_notional=("put_notional", "sum"),
                     oi=("oi", "sum")))
        agg["total_notional"] = agg["call_notional"] + agg["put_notional"]
        agg["total_vol"] = agg["call_vol"] + agg["put_vol"]
        agg["vol_oi"] = agg["total_vol"] / agg["oi"].replace(0, np.nan)
        ranked = agg.sort_values("total_notional", ascending=False).head(top)
        rows = [{
            "strike": float(r.strike),
            "call_vol": _clean(r.call_vol), "put_vol": _clean(r.put_vol),
            "call_notional": _clean(r.call_notional), "put_notional": _clean(r.put_notional),
            "total_notional": _clean(r.total_notional),
            "oi": _clean(r.oi), "vol_oi": _clean(r.vol_oi),
            "bias": "call" if r.call_notional >= r.put_notional else "put",
        } for r in ranked.itertuples(index=False)]
        return {
            "ticker": ticker, "spot": _clean(spot), "rows": rows,
            "totals": {
                "call_notional": _clean(agg["call_notional"].sum()),
                "put_notional": _clean(agg["put_notional"].sum()),
                "call_vol": _clean(agg["call_vol"].sum()),
                "put_vol": _clean(agg["put_vol"].sum()),
                "total_notional": _clean(agg["total_notional"].sum()),
                "top_strike": float(ranked.iloc[0]["strike"]) if len(ranked) else None,
            },
        }

    try:
        return _cached(f"flow:{ticker}:{top}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


@app.get("/api/oi/{ticker}", dependencies=GATED)
def oi(ticker: str, window: int = Query(20, ge=5, le=60)):
    """Call/put open interest per strike (and each as a share of total OI)
    — powers the OI and % OI view."""
    ticker = ticker.upper().strip()

    def _compute():
        oc = _options(ticker)
        chain, spot = oc.chain, oc.spot
        tbl = (chain.groupby(["strike", "type"], as_index=False)["oi"].sum()
               .pivot(index="strike", columns="type", values="oi").fillna(0.0))
        if "call" not in tbl:
            tbl["call"] = 0.0
        if "put" not in tbl:
            tbl["put"] = 0.0
        total = float(tbl["call"].sum() + tbl["put"].sum()) or 1.0
        step = _strike_step(tbl.index.to_numpy())
        lo, hi = spot - window * step, spot + window * step
        view = tbl[(tbl.index >= lo) & (tbl.index <= hi)].sort_index()
        return {
            "ticker": ticker, "spot": _clean(spot),
            "strikes": [float(s) for s in view.index],
            "call_oi": [float(v) for v in view["call"]],
            "put_oi": [float(v) for v in view["put"]],
            "call_pct": [float(v) / total for v in view["call"]],
            "put_pct": [float(v) / total for v in view["put"]],
        }

    try:
        return _cached(f"oi:{ticker}:{window}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


@app.get("/api/gex_heatmap/{ticker}", dependencies=GATED)
def gex_heatmap(ticker: str, window: int = Query(18, ge=5, le=60),
                exp: int = Query(4, ge=1, le=12),
                convention: str = Query(None, description="DEX: oi_net (defecto) | dealer")):
    """GEX **and** DEX on a strike × days-to-expiry grid — the exposure heat
    map table. Returns dense matrices `z_gex`/`z_dex` (indexed
    [strike_index][col_index]) plus the strike and DTE-column axes, so the
    frontend can toggle GEX↔DEX without a refetch. `exp` sets how many
    expiries deep the grid goes (the Espectro 3D view asks for more)."""
    ticker = ticker.upper().strip()
    conv = _dex_convention(convention)

    def _compute():
        oc = _options(ticker, max_expiries=exp)
        chain, spot = oc.chain, oc.spot
        asof = timeutil.now_utc()
        ctx = _ctx(spot, asof, conv)
        _meta_dex(conv)

        gex_grid = exposures.gex_by_strike_expiry(chain, ctx)
        dex_grid = exposures.dex_by_strike_expiry(chain, ctx)
        step = _strike_step(gex_grid["strike"])
        lo, hi = spot - window * step, spot + window * step

        in_win = gex_grid[(gex_grid["strike"] >= lo) & (gex_grid["strike"] <= hi)]
        width = _bucket_width(in_win["strike"])
        if width:
            _meta()["strike_bucket"] = width

        def _pivot(grid, col):
            g = grid[(grid["strike"] >= lo) & (grid["strike"] <= hi)]
            g = _bucket(g, col, width)
            wide = g.pivot(index="strike", columns="expiry", values=col).sort_index()
            return wide.reindex(sorted(wide.columns), axis=1)

        wide_g = _pivot(gex_grid, "gex")
        wide_d = _pivot(dex_grid, "dex")
        # align both matrices on the same strike/expiry axes
        strikes_idx = wide_g.index.union(wide_d.index).sort_values()
        cols_idx = wide_g.columns.union(wide_d.columns).sort_values()
        wide_g = wide_g.reindex(index=strikes_idx, columns=cols_idx)
        wide_d = wide_d.reindex(index=strikes_idx, columns=cols_idx)

        strikes = [float(s) for s in strikes_idx]
        expiries = [pd.Timestamp(c).strftime("%Y-%m-%d") for c in cols_idx]
        dte = timeutil.dte(cols_idx, asof)
        # Celdas sin contratos = null (no 0): el frontend las deja en blanco.
        z_gex = [[_clean(v) for v in row] for row in wide_g.to_numpy()]
        z_dex = [[_clean(v) for v in row] for row in wide_d.to_numpy()]
        return {
            "ticker": ticker, "spot": _clean(spot),
            "strikes": strikes, "expiries": expiries, "dte": dte,
            "z_gex": z_gex, "z_dex": z_dex,
            "z": z_gex,  # back-compat alias
            "units": {"gex": "USD por 1% de movimiento del subyacente",
                      "dex": "USD de delta (Δ·OI·mult·spot)"},
            "dex_convention": conv,
        }

    try:
        return _cached(f"gexheat:{ticker}:{window}:{exp}:{conv}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


@app.get("/api/iv/{ticker}", dependencies=GATED)
def iv_premium(ticker: str):
    """ATM IV vs realized vol (HV10/30/60), premium and term structure."""
    ticker = ticker.upper().strip()

    def _compute():
        oc = _options(ticker)
        chain, spot = oc.chain, oc.spot
        by_exp = exposures.iv_by_expiry(chain, spot)
        iv_atm = float(by_exp["atm_iv"].iloc[0]) if len(by_exp) else float("nan")
        front = iv_atm
        back = float(by_exp["atm_iv"].iloc[-1]) if len(by_exp) else None
        closes = _price_history_fallback(ticker, period="6mo", interval="1d")
        if closes is None or not len(closes):
            raise RuntimeError("Sin histórico diario para este símbolo/plan.")
        snap = ivmod.snapshot(iv_atm, closes, front_iv=front, back_iv=back)
        return {"ticker": ticker, "spot": _clean(spot),
                **{k: _clean(v) if isinstance(v, (int, float)) else v
                   for k, v in snap.as_dict().items()}}

    try:
        return _cached(f"iv:{ticker}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


@app.get("/api/market", dependencies=GATED)
def market_heatmap():
    """Day-change treemap data for the market universe. Falls back to the
    deterministic demo universe if the live vendor returns nothing (e.g. an
    options-only plan can't price the stock universe)."""

    def _compute():
        try:
            df = market.live_heatmap()
        except Exception:
            df = None
        source = "live"
        if df is None or len(df) < 3:
            df = market.demo_heatmap()
            source = "demo"
        s = market.summarize(df)
        rows = [
            {"ticker": r.ticker, "sector": r.sector,
             "price": _clean(r.price), "pct": _clean(r.pct),
             "weight": _clean(r.weight)}
            for r in df.itertuples(index=False)
        ]
        return {
            "source": source,
            "rows": rows,
            "summary": {
                "n_symbols": s.n_symbols, "n_up": s.n_up, "n_down": s.n_down,
                "breadth_pct": _clean(s.breadth_pct),
                "best": {"ticker": s.best[0], "pct": _clean(s.best[1])},
                "worst": {"ticker": s.worst[0], "pct": _clean(s.worst[1])},
            },
        }

    try:
        return _cached("market", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


@app.get("/api/quotes", dependencies=GATED)
def quotes(symbols: str = Query(..., max_length=600)):
    """Último precio, cierre anterior y variación del día para la watchlist
    (hasta 40 símbolos, una sola descarga a Yahoo; caché de 60 s por símbolo).
    CFD, futuros e índices se cotizan en su referencia (US30 → ^DJI…), ver
    profitlab/quotes.py. Un símbolo sin dato vuelve con `error`, nunca inventado."""
    try:
        syms = quotesmod.parse_symbols(symbols)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        rows = quotesmod.get_quotes(syms)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=safe_err(e))
    return {"quotes": rows, "meta": {"generated_at": pd.Timestamp.now(tz="UTC").isoformat(),
                                     "ttl_s": quotesmod.TTL}}


def _atm_iv(chain, spot) -> float | None:
    """IV ATM del primer vencimiento. Si no hay IV real devuelve None (antes
    devolvía un 20 % fijo que se mostraba como si fuera dato)."""
    try:
        by_exp = exposures.iv_by_expiry(chain, spot)
        if len(by_exp):
            v = float(by_exp["atm_iv"].iloc[0])
            if v and v == v and v > 0:  # finite & positive
                return v
    except Exception:
        pass
    return None


def _bucket_width(strikes, max_rows: int = 40) -> float | None:
    """Ancho de tramo "redondo" para que la rejilla tenga ≤ max_rows strikes.
    En índices (SPX, NDX) el open interest se concentra en strikes redondos y
    los intermedios casi no tienen contratos: sin agrupar, la superficie sale
    en dientes de sierra. Agrupar SUMA la exposición de cada tramo (no inventa
    ni suaviza datos). None = no hace falta agrupar."""
    ks = np.sort(np.unique(np.asarray(strikes, dtype=float)))
    if len(ks) <= max_rows:
        return None
    base = _strike_step(ks)
    raw = (ks[-1] - ks[0]) / max_rows
    for m in (1, 2, 2.5, 5, 10, 20, 25, 50, 100, 200, 250, 500):
        w = base * m
        if w >= raw:
            return float(w)
    return float(raw)


def _bucket(grid: pd.DataFrame, col: str, width: float | None) -> pd.DataFrame:
    if not width:
        return grid
    g = grid.copy()
    g["strike"] = np.round(g["strike"] / width) * width
    return g.groupby(["strike", "expiry"], as_index=False)[col].sum()


def _delta_surface_legacy(ticker: str, kind: str):
    """Formato v1 (OBSOLETO): delta teórico Black-Scholes de una opción ATM
    sobre una rejilla spot × días, con la IV ATM real del activo. Solo para
    clientes antiguos; no es exposición."""
    def _compute():
        oc = _options(ticker)
        iv = _atm_iv(oc.chain, oc.spot)
        if iv is None:
            raise RuntimeError("Sin IV ATM real para la superficie teórica.")
        ctx = exposures.ChainContext(spot=oc.spot, asof=timeutil.now_utc())
        spot_axis, days_axis, grid = exposures.delta_surface(ctx, strike=oc.spot, iv=iv,
                                                             days_max=60, kind=kind)
        _meta_warn("Formato obsoleto (delta teórico). Actualiza la app para ver la exposición real.")
        return {
            "ticker": ticker, "spot": _clean(oc.spot), "kind": kind, "iv": _clean(iv),
            "spot_axis": [float(x) for x in spot_axis],
            "days_axis": [float(d) for d in days_axis],
            "z": [[_clean(x) for x in row] for row in grid],
            "deprecated": True,
        }
    try:
        return _cached(f"dsurf_v1:{ticker}:{kind}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


@app.get("/api/delta_surface/{ticker}", dependencies=GATED)
def delta_surface(ticker: str,
                  kind: str = Query("net"),
                  exp: int = Query(8, ge=2, le=12),
                  window: int = Query(24, ge=5, le=60),
                  v: int = Query(1, ge=1, le=2),
                  convention: str = Query(None, description="oi_net (defecto) | dealer")):
    """Delta Surface = exposición delta por strike × vencimiento, construida con
    el open interest REAL de la cadena.

    Para cada contrato:  DEX = s · Δ_BS(spot, K, T, r, IV) · OI · mult · spot
      · convention=oi_net (defecto): s = +1 → delta neta del OI (calls > 0,
        puts < 0). No supone quién está largo o corto: cambia de signo por strike.
      · convention=dealer: s = +1 calls, −1 puts → SUPUESTO de dealers largos en
        calls y cortos en puts (coherente con el GEX). Estimación declarada.
    T = hasta las 16:00 NY del vencimiento (profitlab.timeutil). Unidades: USD
    de delta. Devuelve las tres matrices (net, call, put) para que la app cambie
    de vista y compare calls/puts sin otra descarga; `z` = la de `kind`."""
    ticker = ticker.upper().strip()
    kind = kind.lower().strip()
    if v < 2:
        # COMPATIBILIDAD: apps ya instaladas (<= 1.3) piden sin `v` y esperan el
        # formato antiguo (spot_axis/days_axis). Se les sigue sirviendo, marcado
        # como obsoleto, hasta que actualicen. La app nueva pide v=2.
        return _delta_surface_legacy(ticker, kind if kind in ("call", "put") else "call")
    if kind not in ("net", "call", "put"):
        kind = "net"
    conv = _dex_convention(convention)

    def _compute():
        oc = _options(ticker, max_expiries=exp)
        chain, spot = oc.chain, oc.spot
        if chain["oi"].fillna(0).sum() <= 0:
            raise RuntimeError("La cadena no trae open interest: no se puede calcular exposición.")
        asof = timeutil.now_utc()
        ctx = _ctx(spot, asof, conv)
        _meta_dex(conv)
        is_call = (chain["type"].str.lower() == "call").to_numpy()
        full = exposures.dex_by_strike_expiry(chain, ctx)
        step = _strike_step(full["strike"])
        lo, hi = spot - window * step, spot + window * step
        width = _bucket_width(full[(full["strike"] >= lo) & (full["strike"] <= hi)]["strike"])
        if width:
            _meta()["strike_bucket"] = width

        def _wide(sub):
            if not len(sub):
                return pd.DataFrame()
            g = exposures.dex_by_strike_expiry(sub, ctx)
            g = g[(g["strike"] >= lo) & (g["strike"] <= hi)]
            g = _bucket(g, "dex", width)
            return g.pivot(index="strike", columns="expiry", values="dex")

        w_call, w_put = _wide(chain[is_call]), _wide(chain[~is_call])
        rows = w_call.index.union(w_put.index).sort_values()
        cols = w_call.columns.union(w_put.columns).sort_values()
        w_call = w_call.reindex(index=rows, columns=cols)
        w_put = w_put.reindex(index=rows, columns=cols)
        # Neto = calls + puts; una celda es null solo si no hay NINGÚN contrato.
        w_net = w_call.add(w_put, fill_value=0.0)
        w_net = w_net.where(~(w_call.isna() & w_put.isna()))
        if len(rows) < 3 or len(cols) < 1:
            raise RuntimeError("Datos insuficientes para la superficie (pocos strikes/vencimientos).")
        _meta()["method"] = f"dex_by_strike_expiry · {conv}"

        def _z(w):
            return [[_clean(x) for x in row] for row in w.to_numpy()]

        mats = {"net": w_net, "call": w_call, "put": w_put}
        return {
            "ticker": ticker, "spot": _clean(spot), "kind": kind,
            "unit": "USD delta", "dex_convention": conv,
            "strikes": [float(x) for x in rows],
            "expiries": [pd.Timestamp(c).strftime("%Y-%m-%d") for c in cols],
            "dte": timeutil.dte(cols, asof),
            "z": _z(mats[kind]),                     # [strike][vencimiento]
            "z_net": _z(w_net), "z_call": _z(w_call), "z_put": _z(w_put),
            "total_dex": _clean(float(np.nansum(mats[kind].to_numpy()))),
            "totals": {k: _clean(float(np.nansum(m.to_numpy()))) for k, m in mats.items()},
        }

    try:
        return _cached(f"dsurf:{ticker}:{kind}:{exp}:{window}:{conv}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


import threading  # noqa: E402

# ── Barras intradía: caché compartida + mejor fuente + último dato bueno ─────
# Antes cada vista (Volume Profile, drifts, niveles, chart) descargaba sus
# propias barras de Yahoo en cada actualización y por cada usuario: muchas
# peticiones desde la IP de Render → Yahoo la bloqueaba. Ahora una sola
# descarga por (símbolo, intervalo, periodo) cada PROFITLAB_BARS_TTL segundos,
# compartida por todas las vistas y usuarios, con un solo hilo descargando.
_BARS_CACHE: dict = {}          # key -> (time, df, source)
_BARS_GOOD: dict = {}           # key -> (time, df, source)   último dato válido
_BARS_LOCKS: dict = {}
_BARS_GLOBAL = threading.Lock()


def _bars_ttl() -> float:
    return float(os.environ.get("PROFITLAB_BARS_TTL", "60"))


def _expected_session_date():
    """Fecha de la sesión que debería existir ya (hora NY): hoy si es día
    hábil y ya abrió; si no, el día hábil anterior (sin calendario de feriados:
    si no hay datos se usa la fuente más reciente disponible)."""
    now = pd.Timestamp.now(tz=MARKET_TZ).tz_localize(None)
    d = now.normalize()
    if now.weekday() < 5 and now.hour * 60 + now.minute >= RTH_START:
        return d.date()
    d -= pd.Timedelta(days=1)
    while d.weekday() >= 5:
        d -= pd.Timedelta(days=1)
    return d.date()


def _bars_loaders(ticker: str, interval: str, period: str):
    loaders = [("vendor", lambda: pdata.intraday_bars(ticker, interval=interval, period=period))]
    yahoo_only = ticker.startswith("^") or "=" in ticker   # índice/futuro de Yahoo: el proveedor no lo tiene
    if yahoo_only:
        loaders = []
    # yfinance library: the maintained free source. It handles Yahoo's
    # cookie/crumb handshake, so it's the right fallback for ETFs / indices an
    # options-only plan can't price (QQQ, SPY, ^SPX…). Keep it pinned recent in
    # requirements.txt — an outdated build (Yahoo API drift) is the usual cause
    # of "Sin barras intradía" in production.
    if yahoo_only or pdata.vendor_name() not in ("yf", "yfinance"):
        from profitlab.data import yfinance as _yf
        loaders.append(("yfinance", lambda: _yf.intraday_bars(ticker, interval=interval, period=period)))
    # Last-resort: Yahoo's v8 endpoint directly (no yfinance dependency).
    from profitlab.data import yahoo_direct as _yd
    loaders.append(("yahoo", lambda: _yd.intraday_bars(ticker, interval=interval, period=period)))
    return loaders


def _fetch_best_bars(ticker: str, interval: str, period: str):
    """Prueba las fuentes en orden y se queda con la PRIMERA que tenga la
    sesión esperada; si ninguna la tiene, con la más reciente. Así un plan
    Basic de Massive (velas solo hasta ayer) no tapa a Yahoo con las de hoy."""
    want = _expected_session_date()
    best, best_src, best_last, errors = None, None, None, []
    for name, loader in _bars_loaders(ticker, interval, period):
        try:
            df = loader()
            if df is None or not len(df):
                errors.append(f"{name}: vacío")
                continue
            last = pd.Timestamp(pd.to_datetime(df["ts"]).max())
            if best_last is None or last > best_last:
                best, best_src, best_last = df, name, last
            if last.date() >= want:
                break
            errors.append(f"{name}: última barra {last.date()} (atrasada)")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {safe_err(e, 80)}")
    return best, best_src, errors


def _intraday_bars_fallback(ticker: str, interval: str = "1m", period: str = "1d"):
    """Barras intradía (ts en hora de Nueva York) desde la caché compartida.
    Registra en `meta` la fuente, la edad de la caché y si es un dato de
    respaldo (último válido) porque todas las fuentes fallaron."""
    key = (ticker.upper(), interval, period)
    with _BARS_GLOBAL:
        lock = _BARS_LOCKS.setdefault(key, threading.Lock())
    with lock:
        now = time.time()
        hit = _BARS_CACHE.get(key)
        if hit and now - hit[0] < _bars_ttl():
            ts0, df, src, errors = hit[0], hit[1], hit[2], []
        else:
            df, src, errors = _fetch_best_bars(ticker, interval, period)
            ts0 = now
            if df is not None:
                _BARS_CACHE[key] = (now, df, src)
                _BARS_GOOD[key] = (now, df, src)
            elif key in _BARS_GOOD:
                ts0, df, src = _BARS_GOOD[key]
                _meta_warn(f"Todas las fuentes de barras fallaron; se usa el último dato válido "
                           f"de hace {int((now - ts0) / 60)} min.")
    m = _META.get()
    if m is not None:
        if errors:
            m["bars_errors"] = errors
        if df is not None:
            m["bars_source"] = src if src != "vendor" else pdata.vendor_name()
            m["bars_cache_age_s"] = round(time.time() - ts0, 1)
    if df is not None and src in ("yfinance", "yahoo"):
        _meta_warn(f"Velas de {ticker} desde la fuente secundaria: la principal no entrega "
                   "las de hoy para este instrumento.")
    return None if df is None else df.copy()


def _price_history_fallback(ticker: str, period: str = "6mo", interval: str = "1d"):
    """Best-effort daily closes: the live vendor (Massive) first, then yfinance.
    Massive's options-only plan can't price stock/ETF aggregates, so views that
    need realized-vol history (IV premium) would otherwise 502. yfinance serves
    free daily closes and is the right fallback here."""
    loaders = [lambda: pdata.price_history(ticker, period=period, interval=interval)]
    if pdata.vendor_name() not in ("yf", "yfinance"):
        from profitlab.data import yfinance as _yf
        loaders.append(lambda: _yf.price_history(ticker, period=period, interval=interval))
    for loader in loaders:
        try:
            ser = loader()
            if ser is not None and len(ser):
                return ser
        except Exception:
            continue
    return None


def _clean_bars(bars: pd.DataFrame) -> pd.DataFrame:
    """Validación de barras: sin cierres nulos, sin timestamps duplicados,
    en orden cronológico y sin OHLC incoherente (high < low)."""
    b = bars.dropna(subset=["close"]).copy()
    b["ts"] = pd.to_datetime(b["ts"])
    n0 = len(b)
    b = b.drop_duplicates(subset="ts", keep="last").sort_values("ts")
    if len(b) < n0:
        _meta_warn(f"Se descartaron {n0 - len(b)} barras duplicadas.")
    bad = (b["high"] < b["low"])
    if bad.any():
        _meta_warn(f"Se descartaron {int(bad.sum())} barras con high < low.")
        b = b[~bad]
    return b.reset_index(drop=True)


def _rth(bars: pd.DataFrame, start_min: int = RTH_START, end_min: int = RTH_END) -> pd.DataFrame:
    ts = pd.to_datetime(bars["ts"])
    mins = ts.dt.hour * 60 + ts.dt.minute
    return bars[(mins >= start_min) & (mins < end_min)]


def _check_fresh(bars: pd.DataFrame) -> None:
    """Marca datos congelados: con el mercado abierto, la última barra no debe
    tener más de 20 min de antigüedad."""
    if not len(bars):
        return
    now = pd.Timestamp.now(tz=MARKET_TZ).tz_localize(None)
    last = pd.Timestamp(bars["ts"].iloc[-1])
    m = _META.get()
    if m is not None:
        m["bars_last_ts"] = last.isoformat()
        m["bars_session"] = last.strftime("%Y-%m-%d")
    open_now = now.weekday() < 5 and RTH_START <= now.hour * 60 + now.minute < RTH_END
    if open_now and last.date() == now.date():
        age = (now - last).total_seconds() / 60
        if age > 20:
            _meta_warn(f"Datos desactualizados: la última barra tiene {age:.0f} min con el mercado abierto.")
    elif open_now:
        _meta_warn("Mercado abierto pero sin barras de hoy: se muestra la sesión anterior.")


def _session_bars(ticker: str, start_min: int = RTH_START, end_min: int = RTH_END,
                  interval: str = "1m", period: str = "5d"):
    """Barras de la ÚLTIMA SESIÓN REGULAR (09:30–16:00 hora de Nueva York) del
    símbolo de barras del instrumento (los índices y CFD usan su ETF, que sí
    tiene volumen). Antes la ventana era 08:00–15:00 sobre timestamps en UTC
    (Massive) o en hora local (Yahoo): con Massive se quedaba con el
    premercado y desde las 19:00 de NY la ventana salía vacía."""
    inst = instruments.resolve(ticker)
    sym = inst.bars
    if not sym:
        raise RuntimeError(f"{inst.symbol} no tiene un subyacente con barras/volumen.")
    m = _META.get()
    if m is not None:
        m["instrument"] = m.get("instrument") or inst.to_dict()
        m["bars_symbol"] = sym
        m["bars_interval"] = interval
    if sym != inst.symbol and inst.proxy:
        _meta_notice(inst.note)
    raw = _intraday_bars_fallback(sym, interval=interval, period=period)
    if raw is None or not len(raw):
        return None
    bars = _rth(_clean_bars(raw), start_min, end_min)
    if not len(bars):
        return None
    days = pd.to_datetime(bars["ts"]).dt.normalize()
    bars = bars[days == days.max()].reset_index(drop=True)   # última sesión con datos
    _check_fresh(bars)
    return bars


# Minutes per bar, for sizing the history window of _history_bars.
_IV_MIN = {"1m": 1, "2m": 2, "3m": 3, "5m": 5, "15m": 15, "30m": 30,
           "60m": 60, "1h": 60}


def _history_bars(ticker: str, interval: str = "5m", min_bars: int = 1000,
                  start_min: int = RTH_START, end_min: int = RTH_END):
    """Multi-day intraday bars for the GexBot chart: at least `min_bars`
    regular-hours candles. Unlike `_session_bars` (latest day only, for the
    intraday drift views), this reaches back enough calendar days to gather the
    requested count, keeps the same regular-hours window so sessions stay clean,
    and returns the most recent `min_bars` bars. Lightweight Charts spaces bars
    by index, so the overnight gaps between sessions render seamlessly."""
    im = _IV_MIN.get(interval, 5)
    per_day = max(1, (end_min - start_min) // im)             # ~84 bars/day @5m
    trading_days = -(-min_bars // per_day)                    # ceil division
    cal_days = int(trading_days / 5 * 7) + 7                  # weekends + holidays
    # Smallest recognised period string covering the calendar span we need.
    period = next((p for p, d in (("5d", 7), ("1mo", 35), ("3mo", 95),
                                   ("6mo", 185), ("1y", 400), ("2y", 760))
                   if d >= cal_days), "5y")
    bars = _intraday_bars_fallback(ticker, interval=interval, period=period)
    if bars is None or not len(bars):
        return None
    bars = bars.dropna(subset=["close"]).copy()
    ts = pd.to_datetime(bars["ts"])
    mins = ts.dt.hour * 60 + ts.dt.minute
    bars = bars[(mins >= start_min) & (mins <= end_min)]
    bars = bars.sort_values("ts").reset_index(drop=True)
    if len(bars) > min_bars:
        bars = bars.iloc[-min_bars:].reset_index(drop=True)
    return bars


# Muestras OBSERVADAS de la prima acumulada del día: cada vez que Net Drift se
# recalcula (≈ cada 30 s mientras alguien mira) se guarda el total del
# proveedor con su hora. Es la única parte de la curva que no es un modelo.
# Vive en memoria: un reinicio del servidor empieza de cero (se declara).
_DRIFT_OBS: dict = {}
_DRIFT_OBS_MAX = 1200


def _drift_observe(key: str, tot: dict, now: pd.Timestamp | None = None) -> dict | None:
    now = now if now is not None else pd.Timestamp.now(tz=MARKET_TZ).tz_localize(None)
    delay = int(os.environ.get("PROFITLAB_DATA_DELAY_MIN", "15"))
    t = now - pd.Timedelta(minutes=delay)           # hora a la que corresponde el dato
    mins = t.hour * 60 + t.minute
    rec = _DRIFT_OBS.get(key)
    if rec is None or rec["session"] != t.date():
        rec = {"session": t.date(), "t": [], "calls": [], "puts": []}
        _DRIFT_OBS[key] = rec
    in_rth = t.weekday() < 5 and RTH_START <= mins <= RTH_END
    if in_rth and tot["gross"] > 0:
        last = (rec["calls"][-1], rec["puts"][-1]) if rec["t"] else None
        if last != (tot["calls"], tot["puts"]):
            rec["t"].append(t.strftime("%Y-%m-%dT%H:%M:%S"))
            rec["calls"].append(tot["calls"])
            rec["puts"].append(tot["puts"])
            if len(rec["t"]) > _DRIFT_OBS_MAX:
                for k in ("t", "calls", "puts"):
                    rec[k] = rec[k][-_DRIFT_OBS_MAX:]
    return rec if len(rec["t"]) >= 2 else None


def _no_volume_reason(now: pd.Timestamp | None = None) -> str:
    now = now if now is not None else pd.Timestamp.now(tz=MARKET_TZ).tz_localize(None)
    mins = now.hour * 60 + now.minute
    delay = int(os.environ.get("PROFITLAB_DATA_DELAY_MIN", "15"))
    if now.weekday() >= 5:
        return "Mercado cerrado (fin de semana): el proveedor no trae prima negociada."
    if mins < RTH_START:
        return "Premercado: aún no hay prima de opciones negociada hoy. La sesión regular abre a las 09:30 (NY)."
    if mins < RTH_START + delay + 2:
        return "Primeros minutos de la sesión: la prima aparecerá en breve."
    return "La cadena no trae volumen negociado hoy (plan sin volumen de opciones o feriado)."


@app.get("/api/net_drift/{ticker}", dependencies=GATED)
def net_drift(ticker: str, exp: int = Query(8, ge=1, le=12),
              strike_pct: float = Query(0.20, ge=0.05, le=0.30)):
    """Net Drift: prima de opciones NEGOCIADA hoy en calls y en puts.

    Definición formal: profitlab/premium_drift.py y METODOLOGIA.md §Net Drift.
      · Totales REALES: Σ volumen × precio × multiplicador, con el VWAP del día
        del contrato si el proveedor lo da (exacto) o el mid / último (aprox.).
        Ámbito acotado y declarado: `exp` vencimientos y strikes ±`strike_pct`.
      · Curva intradía ESTIMADA (reparto del total por volumen × dirección de
        cada vela) + muestras OBSERVADAS del total desde que el servidor mira.
      · Sin prima negociada (premercado, fin de semana, primeros minutos con el
        retraso del proveedor) → respuesta 200 con `state="no_volume"` y el
        motivo, no un error 502."""
    ticker = ticker.upper().strip()
    pct = round(float(strike_pct), 2) if isinstance(strike_pct, (int, float)) else 0.20

    def _compute():
        oc = _options(ticker, max_expiries=exp, strike_pct=pct)
        tot = premium_drift.premium_totals(oc.chain)
        scope = {"expiries": int(oc.chain["expiry"].nunique()), "strike_pct": pct,
                 "contracts": int(len(oc.chain)), "underlying": oc.underlying}
        m = _meta()
        m["method"] = "net_drift_v2_prima_negociada"
        m["price_source_share"] = tot["price_source_share"]
        if tot["price_source_share"].get("vwap", 0) < 0.999 and tot["gross"] > 0:
            share = 100 * (1 - tot["price_source_share"].get("vwap", 0))
            _meta_estimated("premium_price", f"{share:.0f}% de la prima valorada con mid/último (sin VWAP del contrato)")
        if tot["unpriced_volume"] > 0:
            _meta_warn(f"{tot['unpriced_volume']:,.0f} contratos negociados sin precio (ni VWAP, ni cotización, "
                       "ni último): no suman prima.")

        bars, bars_err = None, None
        try:
            bars = _session_bars(ticker)
        except Exception as e:  # noqa: BLE001 — sin velas también se muestran los totales
            bars_err = safe_err(e, 120)
        ts = [] if bars is None else [pd.Timestamp(x).strftime("%Y-%m-%dT%H:%M:%S") for x in bars["ts"]]
        close = np.array([]) if bars is None else bars["close"].to_numpy(dtype=float)
        base = {
            "ticker": ticker, "spot": _clean(oc.spot),
            "t": [x[11:16] for x in ts], "ts": ts,
            "price": [_clean(v) for v in close],
            "price_symbol": instruments.resolve(ticker).bars,
            "scope": scope,
            "totals": {
                "call_drift": _clean(tot["calls"]), "put_drift": _clean(-tot["puts"]),
                "net": _clean(tot["net"]), "gross": _clean(tot["gross"]),
                "call_volume": _clean(tot["call_volume"]), "put_volume": _clean(tot["put_volume"]),
                "last": _clean(close[-1]) if len(close) else None,
            },
            "call_drift": [], "put_drift": [], "observed": None,
        }
        if tot["gross"] <= 0:
            msg = _no_volume_reason()
            _meta_warn(msg)
            return {**base, "state": "no_volume", "message": msg}

        obs = _drift_observe(f"{ticker}:{exp}:{pct}", tot)
        if obs:
            base["observed"] = {"ts": list(obs["t"]), "call": [_clean(v) for v in obs["calls"]],
                                "put": [_clean(-v) for v in obs["puts"]]}
            _meta()["observed_note"] = ("Muestras reales del total acumulado tomadas por el servidor "
                                        "con la hora real del dato. "
                                        "Se reinician si el servidor se reinicia.")
        if bars is None or not len(close):
            msg = "Sin velas intradía del subyacente: se muestran solo los totales reales."
            if bars_err:
                msg += f" ({bars_err})"
            _meta_warn(msg)
            return {**base, "state": "no_bars", "message": msg}

        if m.get("bars_session") and m["bars_session"] != timeutil.today_ny().strftime("%Y-%m-%d") and timeutil.today_ny().weekday() < 5:
            _meta_warn(f"La curva usa las velas de la sesión {m['bars_session']}; los totales son los que "
                       "publica hoy el proveedor.")
        vol = pd.to_numeric(bars.get("volume", 1.0), errors="coerce").fillna(0.0).to_numpy(dtype=float)
        curve = premium_drift.estimated_curve(close, vol, tot["calls"], tot["puts"])
        _meta_estimated("curve", "reparto del total diario por volumen×dirección de cada vela (k=1.2)")
        return {**base, "state": "ok",
                "call_drift": [_clean(v) for v in curve["call"]],
                "put_drift": [_clean(v) for v in curve["put"]]}

    try:
        return _cached(f"drift:{ticker}:{exp}:{pct}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


def _multi_session_bars(ticker: str, sessions: int):
    """Últimas `sessions` sesiones regulares (barras de 1m para 1 sesión, 5m
    para varias) del símbolo con volumen del instrumento."""
    if sessions <= 1:
        return _session_bars(ticker)
    inst = instruments.resolve(ticker)
    if not inst.bars:
        raise RuntimeError(f"{inst.symbol} no tiene un subyacente con volumen.")
    m = _META.get()
    if m is not None:
        m["instrument"] = m.get("instrument") or inst.to_dict()
        m["bars_symbol"] = inst.bars
        m["bars_interval"] = "5m"
    if inst.proxy:
        _meta_notice(inst.note)
    period = "1mo" if sessions <= 15 else "3mo"
    raw = _intraday_bars_fallback(inst.bars, interval="5m", period=period)
    if raw is None or not len(raw):
        return None
    bars = _rth(_clean_bars(raw))
    days = pd.to_datetime(bars["ts"]).dt.normalize()
    keep = sorted(days.unique())[-sessions:]
    bars = bars[days.isin(keep)].reset_index(drop=True)
    _check_fresh(bars)
    return bars


# ── Equivalente en el instrumento del trader (decisión D3) ──────────────────
# Los niveles se calculan sobre el proxy (QQQ, GLD, DIA…). Para mostrarlos
# también en el precio que ve el trader se usa la razón de precios en el último
# minuto común: equivalente = nivel × (referencia / proxy). Es una ESTIMACIÓN:
# no incluye la base entre el CFD de cada bróker y la referencia pública.
_REF_CACHE: dict = {}


def _ref_bars(sym: str):
    hit = _REF_CACHE.get(sym)
    if hit and time.time() - hit[0] < _bars_ttl():
        return hit[1]
    from profitlab.data import yfinance as _yf, yahoo_direct as _yd
    for loader in (_yf.intraday_bars, _yd.intraday_bars):
        try:
            df = loader(sym, interval="1m", period="5d")
            if df is not None and len(df):
                _REF_CACHE[sym] = (time.time(), df)
                return df
        except Exception:  # noqa: BLE001
            continue
    return None


def _cfd_equiv(inst, proxy_sym: str, proxy_bars=None) -> dict | None:
    if not inst.ref or not proxy_sym:
        return None
    if proxy_bars is None:
        proxy_bars = _ref_bars(proxy_sym)       # 1 min, caché compartida; no altera `meta`
    if proxy_bars is None or not len(proxy_bars):
        _meta_warn(f"Sin velas de {proxy_sym}: no se calcula el equivalente en {inst.symbol}.")
        return None
    ref = _ref_bars(inst.ref)
    if ref is None or not len(ref):
        _meta_warn(f"Sin precio de {inst.ref_label} ({inst.ref}): no se calcula el equivalente.")
        return None
    a = proxy_bars[["ts", "close"]].dropna().copy()
    b = ref[["ts", "close"]].dropna().copy()
    a["ts"] = pd.to_datetime(a["ts"]).dt.floor("min")
    b["ts"] = pd.to_datetime(b["ts"]).dt.floor("min")
    j = a.merge(b, on="ts", suffixes=("_p", "_r"))
    j = j[(j["close_p"] > 0) & (j["close_r"] > 0)]
    if not len(j):
        _meta_warn(f"{proxy_sym} y {inst.ref} no tienen un minuto en común: sin equivalente.")
        return None
    last = j.iloc[-1]
    ratio = float(last["close_r"] / last["close_p"])
    if abs(ratio - 1.0) < 0.001:            # el proxy ya cotiza en la escala del trader
        return None
    _meta_estimated("cfd_equivalent", f"nivel × ({inst.ref}/{proxy_sym}) en el último minuto común")
    return {"symbol": inst.symbol, "ref": inst.ref, "ref_label": inst.ref_label, "proxy": proxy_sym,
            "ratio": ratio, "proxy_price": float(last["close_p"]), "ref_price": float(last["close_r"]),
            "asof": pd.Timestamp(last["ts"]).isoformat()}


@app.get("/api/volume_profile/{ticker}", dependencies=GATED)
def volume_profile(ticker: str, bins: int = Query(48, ge=10, le=160),
                   sessions: int = Query(1, ge=1, le=30),
                   value_area: float = Query(0.70, ge=0.5, le=0.95),
                   method: str = Query("range"),
                   row_size: float | None = Query(None, gt=0)):
    """Volume Profile de las últimas `sessions` sesiones regulares
    (1 = sesión, 5 = semana, 20 = mes, N = rango personalizado).

    ESTIMACIÓN DESDE VELAS OHLCV (profitlab/volume_profile.py): el volumen de
    cada vela se reparte en la rejilla de precios según `method` ("range":
    proporcional al solape del rango [low, high] con cada fila; "close"; "hlc3").
    Devuelve POC/VAH/VAL/HVN/LVN del compuesto, POC/VAH/VAL en desarrollo (vela
    a vela, reiniciado en cada sesión), el perfil final de cada sesión y, para
    CFD/futuros/índices, el equivalente estimado en el instrumento del trader."""
    ticker = ticker.upper().strip()
    # Llamada directa (tests/otros endpoints): los Query() por defecto no son valores.
    method = method if isinstance(method, str) else "range"
    row_size = row_size if isinstance(row_size, (int, float)) else None
    if method not in vpmod.METHODS:
        raise HTTPException(status_code=422, detail=f"method debe ser uno de {', '.join(vpmod.METHODS)}")
    va = round(round(float(value_area) * 20) / 20, 2)           # pasos de 5 %: acota la caché
    row = float(f"{row_size:.3g}") if row_size else None

    def _compute():
        bars = _multi_session_bars(ticker, sessions)
        if bars is None or not len(bars):
            raise RuntimeError("Sin barras intradía de la sesión regular para este instrumento.")
        bars = bars.dropna(subset=["close"]).reset_index(drop=True)
        vol = pd.to_numeric(bars.get("volume", 0.0), errors="coerce").fillna(0.0)
        if float(vol.sum()) <= 0:
            raise RuntimeError("Las barras no traen volumen: no se puede construir el perfil.")
        H = bars["high"].to_numpy(dtype=float)
        L = bars["low"].to_numpy(dtype=float)
        Cl = bars["close"].to_numpy(dtype=float)
        V = vol.to_numpy(dtype=float)
        try:
            edges = vpmod.grid(L, H, Cl, bins=bins, row_size=row)
        except ValueError as e:
            raise RuntimeError(str(e)) from None
        vp = vpmod.compute(H, L, Cl, V, value_area=va, method=method, edges=edges)
        vp.update(vpmod.nodes(vp["price"], vp["volume"]))
        inst = instruments.resolve(ticker)
        times = [int(pd.Timestamp(x).timestamp()) for x in bars["ts"]]
        days = pd.to_datetime(bars["ts"]).dt.strftime("%Y-%m-%d").tolist()
        dev = vpmod.developing(H, L, Cl, V, edges, value_area=va, method=method, groups=days)
        vp["developing"] = {"time": times, **{k: [_clean(x) for x in v] for k, v in dev.items()}}
        vp["profiles"] = [
            {"date": p["key"], "start": times[p["first"]], "end": times[p["last"]],
             "poc": p["poc"], "vah": p["vah"], "val": p["val"], "total_volume": p["total_volume"]}
            for p in vpmod.by_group(H, L, Cl, V, days, edges, value_area=va, method=method)
        ]
        vp["ticker"] = ticker
        vp["symbol"] = inst.bars
        vp["sessions"] = sessions
        vp["sessions_found"] = len(vp["profiles"])
        if vp["sessions_found"] < sessions:
            _meta_warn(f"Se pidieron {sessions} sesiones y el proveedor entregó {vp['sessions_found']}.")
        vp["spot"] = _clean(float(Cl[-1]))
        vp["range_start"] = pd.Timestamp(bars["ts"].iloc[0]).isoformat()
        vp["range_end"] = pd.Timestamp(bars["ts"].iloc[-1]).isoformat()
        vp["cfd"] = _cfd_equiv(inst, inst.bars, bars)
        desc = {"range": "reparto del volumen de cada vela proporcional al solape de su rango con cada fila",
                "close": "todo el volumen de cada vela en su cierre",
                "hlc3": "todo el volumen de cada vela en su precio típico (H+L+C)/3"}[method]
        _meta_estimated("volume_by_price", desc)
        _meta()["method"] = f"volume_profile_ohlcv_v2_{method}"
        # Velas con timestamp UNIX: el ts es hora de NY sin zona; Lightweight
        # Charts muestra UTC, así que el eje enseña el reloj del mercado.
        vp["candles"] = [
            {"time": t, "open": _clean(r.open), "high": _clean(r.high),
             "low": _clean(r.low), "close": _clean(r.close),
             "volume": _clean(getattr(r, "volume", None))}
            for t, r in zip(times, bars.itertuples())
        ]
        return vp

    try:
        return _cached(f"vp:{ticker}:{bins}:{sessions}:{va}:{method}:{row}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


@app.get("/api/levels_chart/{ticker}", dependencies=GATED)
def levels_chart(ticker: str, window: int = Query(24, ge=5, le=60)):
    """Velas de la sesión regular + niveles gamma/delta (call wall, put wall,
    gamma flip, delta wall, major neg delta, max pain) como líneas. Las velas
    son del MISMO subyacente cuyas opciones dan los niveles (antes, en índices,
    niveles del índice sobre velas del ETF quedaban fuera de escala)."""
    ticker = ticker.upper().strip()

    def _compute():
        payload = _gamma_payload(ticker, window)
        und = _meta().get("options_underlying") or ticker
        raw = _intraday_bars_fallback(und, interval="1m", period="5d")
        candles = []
        if raw is not None and len(raw):
            bars = _rth(_clean_bars(raw))
            if len(bars):
                days = pd.to_datetime(bars["ts"]).dt.normalize()
                bars = bars[days == days.max()]
                _check_fresh(bars)
                candles = [
                    {
                        "time": int(pd.Timestamp(r.ts).timestamp()),
                        "open": _clean(r.open), "high": _clean(r.high),
                        "low": _clean(r.low), "close": _clean(r.close),
                        "volume": _clean(getattr(r, "volume", None)),
                    }
                    for r in bars.itertuples()
                ]
        if not candles:
            _meta_warn(f"Sin velas intradía de {und}: se muestran solo los niveles.")
        return {
            "ticker": ticker,
            "spot": payload.get("spot"),
            "levels": payload.get("levels", {}),
            "regime": payload.get("regime", {}),
            "cfd": payload.get("cfd"),
            "candles": candles,
        }

    try:
        return _cached(f"levels_chart:{ticker}:{window}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


# ── GexBot Classic integration ───────────────────────────────────────────────
@app.get("/api/gexbot/whoami", dependencies=GATED)
def gexbot_whoami():
    """Verify the GexBot API key and show the account/plan it belongs to."""
    out = {"configured": gexbotmod.is_configured()}
    if not out["configured"]:
        out["ok"] = False
        out["detail"] = "GEXBOT_API_KEY no configurada en el backend."
        return out
    try:
        out["ok"] = True
        out["whoami"] = gexbotmod.whoami()
    except Exception as e:
        out["ok"] = False
        out["detail"] = safe_err(e)
    return out


def _gexbot_mc_rows(mcd):
    """Normalize the maxchange payload into [{window, strike, value}] for the
    1/5/10/15/30-minute lookbacks (plus 'ahora')."""
    if not isinstance(mcd, dict):
        return []
    order = [("current", "ahora"), ("one", "1m"), ("five", "5m"),
             ("ten", "10m"), ("fifteen", "15m"), ("thirty", "30m")]
    rows = []
    for key, label in order:
        pair = mcd.get(key)
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            rows.append({"window": label, "strike": _clean(pair[0]),
                         "value": _clean(pair[1])})
    return rows


@app.get("/api/gexbot/{ticker}", dependencies=GATED)
def gexbot_chart(ticker: str, category: str = Query("full"),
                 interval: str = Query("5m"),
                 bars: int = Query(1000, ge=100, le=5000)):
    """GexBot Classic data for the Chart view (candles + A + C).

    Candles — real intraday price bars from our price feed (latest session),
    so the chart shows price with GexBot's levels overlaid (GexBot classic
    layout). GexBot's API serves no OHLC, only `spot`.
    A — per-strike net GEX profile (OI and Vol) + key levels (zero gamma,
    major +/-), spot, net GEX and the max-change table.
    C — the per-strike `priors` matrix (1/5/10/15/30-minute lookback GEX,
    vol-based) for the build/drain column."""
    ticker = ticker.upper().strip()

    def _compute():
        snap = gexbotmod.classic(ticker, category)
        try:
            mc = gexbotmod.maxchange(ticker, category)
        except Exception:
            mc = None

        # Real price candles from our feed — GexBot serves no OHLC. We pull a
        # multi-day history (≥ `bars` candles) so the chart has depth, not just
        # today's session.
        candles = []
        try:
            px = _history_bars(ticker, interval=interval, min_bars=bars)
            if px is not None and len(px):
                candles = [
                    {
                        "time": int(pd.Timestamp(r.ts).timestamp()),
                        "open": _clean(r.open), "high": _clean(r.high),
                        "low": _clean(r.low), "close": _clean(r.close),
                    }
                    for r in px.itertuples()
                ]
        except Exception:
            candles = []

        rows = snap["strikes"]
        strikes = [float(r["strike"]) for r in rows]
        gex_oi = [_clean(r["gex_oi"]) for r in rows]
        gex_vol = [_clean(r["gex_vol"]) for r in rows]
        # priors aligned with strikes; pad/truncate to 5 windows (1/5/10/15/30m)
        priors = []
        for r in rows:
            p = list(r.get("priors") or [])
            p = (p + [0.0] * 5)[:5]
            priors.append([_clean(v) for v in p])

        return {
            "ticker": ticker,
            "source": "gexbot",
            "category": snap.get("category"),
            "interval": interval,
            "candles": candles,
            "timestamp": snap.get("timestamp"),
            "spot": _clean(snap.get("spot")),
            "min_dte": snap.get("min_dte"),
            "sec_min_dte": snap.get("sec_min_dte"),
            "zero_gamma": _clean(snap.get("zero_gamma")),
            "major_pos_oi": _clean(snap.get("major_pos_oi")),
            "major_pos_vol": _clean(snap.get("major_pos_vol")),
            "major_neg_oi": _clean(snap.get("major_neg_oi")),
            "major_neg_vol": _clean(snap.get("major_neg_vol")),
            "net_gex_oi": _clean(snap.get("net_gex_oi")),
            "net_gex_vol": _clean(snap.get("net_gex_vol")),
            "delta_risk_reversal": _clean(snap.get("delta_risk_reversal")),
            "strikes": strikes,
            "gex_oi": gex_oi,
            "gex_vol": gex_vol,
            "priors": priors,                   # [[1m,5m,10m,15m,30m], …] vol-based
            "prior_windows": list(gexbotmod.PRIOR_WINDOWS),
            "maxchange_rows": _gexbot_mc_rows(mc),
        }

    try:
        return _cached(f"gexbot:{ticker}:{category}:{interval}:{bars}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


@app.get("/api/gexbot/replay/{ticker}", dependencies=GATED)
def gexbot_replay(ticker: str,
                  category: str = Query("full"),
                  points: int = Query(600, ge=50, le=2000)):
    """Replay/backtest series (B) for the latest end-of-day recording.

    GexBot's hist/eod gives the full intraday series of classic snapshots for
    the last trading day. We downsample to ~`points` and return spot + the
    real evolving levels (zero gamma, major +/-, net GEX) over the session, so
    the Replay page can play the day back with price against GexBot's own
    levels. Cached ~6h (the EOD day changes only once per day)."""
    ticker = ticker.upper().strip()

    def _compute():
        ser = gexbotmod.hist_eod_series(ticker, category, target_points=points)
        pts = [
            {
                "t": p.get("t"),
                "spot": _clean(p.get("spot")),
                "zero_gamma": _clean(p.get("zero_gamma")),
                "major_pos_oi": _clean(p.get("major_pos_oi")),
                "major_neg_oi": _clean(p.get("major_neg_oi")),
                "major_pos_vol": _clean(p.get("major_pos_vol")),
                "major_neg_vol": _clean(p.get("major_neg_vol")),
                "net_gex_oi": _clean(p.get("net_gex_oi")),
                "net_gex_vol": _clean(p.get("net_gex_vol")),
            }
            for p in ser.get("points", [])
        ]
        return {
            "ticker": ticker,
            "source": "gexbot",
            "category": ser.get("category"),
            "date": ser.get("date"),
            "count_raw": ser.get("count_raw"),
            "points": pts,
        }

    try:
        return _cached_eod(f"gexbot_eod:{ticker}:{category}:{points}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


VD_WINDOWS = (10, 20, 60)
HV_WINDOWS = (10, 20, 60, 252)


def _price_bars_symbol(ticker: str) -> tuple[str, "instruments.Instrument"]:
    """Símbolo de PRECIO para la volatilidad realizada. A diferencia del
    Volume Profile no hace falta volumen: VIX usa su propio índice."""
    inst = instruments.resolve(ticker)
    sym = inst.bars or inst.options
    m = _META.get()
    if m is not None:
        m["instrument"] = m.get("instrument") or inst.to_dict()
        m["bars_symbol"] = sym
    if inst.proxy:
        _meta_notice(inst.note)
    if not inst.bars:
        _meta_warn(f"{inst.symbol} no tiene volumen: se mide la volatilidad realizada del propio índice.")
    return sym, inst


def _rth_sessions(raw, n: int):
    if raw is None or not len(raw):
        return None
    b = _rth(_clean_bars(raw))
    if not len(b):
        return None
    days = pd.to_datetime(b["ts"]).dt.normalize()
    keep = sorted(days.unique())[-n:]
    return b[days.isin(keep)].reset_index(drop=True)


@app.get("/api/volatility_drift/{ticker}", dependencies=GATED)
def volatility_drift(ticker: str, window: int = Query(20, ge=5, le=60)):
    """Volatility Drift — volatilidad realizada intradía e histórica frente a la
    implícita. Definiciones: profitlab/realized_vol.py y METODOLOGIA.md.
      · RV intradía (velas 1 m) en ventanas de 10/20/60 min (+ `window`):
        retornos dentro de la sesión, sin el hueco nocturno; la ventana arranca
        en la sesión anterior, así que hay lectura desde la primera vela.
      · z-score de la RV de hoy (09:30→ahora) frente a las sesiones anteriores
        en la misma franja horaria (velas 5 m, ~20 sesiones).
      · HV diaria 10/20/60/252 (cierre a cierre) y Parkinson 20; z de la HV20
        frente a su último año.
      · Estado: expansión / normal / contracción (umbrales documentados).
    Sin IV real, `iv` = null (nunca un valor fijo)."""
    ticker = ticker.upper().strip()

    def _compute():
        sym, inst = _price_bars_symbol(ticker)
        b1 = _rth_sessions(_intraday_bars_fallback(sym, interval="1m", period="5d"), 2)
        if b1 is None or not len(b1):
            raise RuntimeError("Sin barras intradía de la sesión regular para este instrumento.")
        _check_fresh(b1)
        days = pd.to_datetime(b1["ts"]).dt.normalize()
        today = days == days.max()
        close_all = b1["close"].to_numpy(dtype=float)
        rets = rvol.intraday_returns(b1["ts"], close_all)
        n_today = int(today.sum())
        n_valid = int(np.isfinite(rets).sum())
        if n_valid < rvol.Z_MIN_SAMPLE:
            raise RuntimeError(f"Datos insuficientes: {n_valid} retornos de 1 minuto; hacen falta al menos "
                               f"{rvol.Z_MIN_SAMPLE}.")
        wins = sorted(set(VD_WINDOWS) | {int(window)})
        series, partial = {}, 0
        for w in wins:
            full = rvol.rolling_rv(rets, w, 1.0)
            part = rvol.rolling_rv(rets, w, 1.0, min_periods=rvol.Z_MIN_SAMPLE)
            use = np.where(np.isfinite(full), full, part)[today.to_numpy()]
            if w == window:
                partial = int((~np.isfinite(full[today.to_numpy()]) & np.isfinite(use)).sum())
            series[str(w)] = [_clean(v) for v in use]
        if partial:
            _meta_warn(f"Las primeras {partial} lecturas de la ventana de {window} min usan menos de "
                       f"{window} retornos (no hay sesión anterior suficiente).")
        warm = int(min(window, n_today)) if days.nunique() > 1 else 0
        arv = series[str(window)]
        close = close_all[today.to_numpy()]
        valid = [v for v in arv if v is not None]
        if not valid:
            raise RuntimeError("El precio no se movió en la sesión: la volatilidad realizada es cero.")

        # IV ATM del primer vencimiento (dato real o nada).
        iv_atm = None
        try:
            oc = _options(ticker)
            v = _atm_iv(oc.chain, oc.spot)
            iv_atm = v * 100.0 if v is not None else None
        except Exception as e:  # noqa: BLE001
            _meta_warn(f"Sin IV implícita: {safe_err(e, 120)}")
        if iv_atm is None:
            _meta_warn("IV ATM no disponible: solo se muestra la volatilidad realizada.")

        # z-score intradía: misma franja horaria en sesiones anteriores (5 m).
        z_intra, hist_sessions = None, 0
        try:
            b5 = _rth_sessions(_intraday_bars_fallback(sym, interval="5m", period="1mo"), 30)
            if b5 is not None and len(b5):
                last_ts = pd.Timestamp(b5["ts"].iloc[-1])
                upto = last_ts.hour * 60 + last_ts.minute
                by_day = rvol.session_rv_upto(b5["ts"], b5["close"].to_numpy(dtype=float), upto, 5.0)
                now_v = by_day.pop(last_ts.date(), (None, 0))[0]
                hist_sessions = len(by_day)
                z_intra = rvol.zscore(now_v, [v for v, _ in by_day.values()])
                if z_intra:
                    z_intra["upto"] = last_ts.strftime("%H:%M")
                    z_intra["session"] = str(last_ts.date())
        except Exception as e:  # noqa: BLE001
            _meta_warn(f"Sin histórico intradía para el z-score: {safe_err(e, 100)}")
        if z_intra is None:
            _meta_warn(f"z-score intradía no disponible ({hist_sessions} sesiones previas; hacen falta "
                       f"{rvol.Z_MIN_SAMPLE}).")

        # HV diaria y z de la HV20 frente a su último año.
        hv, hv_hist, z_hv = {}, None, None
        try:
            d = _intraday_bars_fallback(sym, interval="1d", period="2y")
            d = None if d is None else _clean_bars(d)
            if d is not None and len(d):
                last_day = pd.Timestamp(d["ts"].iloc[-1]).date()
                if last_day == timeutil.today_ny().date() and not timeutil.after_close_ny():
                    d = d.iloc[:-1]                     # vela diaria de hoy incompleta
                dc = d["close"].to_numpy(dtype=float)
                for w in HV_WINDOWS:
                    s_ = rvol.hv_series(dc, w)
                    hv[f"hv{w}"] = _clean(s_.iloc[-1]) if len(s_) else None
                hv["parkinson20"] = _clean(rvol.parkinson(d["high"], d["low"], 20))
                h20, h60 = rvol.hv_series(dc, 20), rvol.hv_series(dc, 60)
                tail = slice(-252, None)
                hv_hist = {"t": pd.to_datetime(d["ts"]).dt.strftime("%Y-%m-%d").tolist()[tail],
                           "hv20": [_clean(v) for v in h20.to_numpy()[tail]],
                           "hv60": [_clean(v) for v in h60.to_numpy()[tail]]}
                z_hv = rvol.zscore(hv.get("hv20"), h20.dropna().to_numpy()[-253:-1])
        except Exception as e:  # noqa: BLE001
            _meta_warn(f"Sin histórico diario: {safe_err(e, 100)}")
        ratio = (hv["hv10"] / hv["hv60"]) if hv.get("hv10") and hv.get("hv60") else None

        last = float(valid[-1])
        prev_i = max(0, len(arv) - 1 - window)
        prev = next((v for v in arv[prev_i:] if v is not None), last)
        change = last - prev
        direction = "up" if change > 0.5 else ("down" if change < -0.5 else "flat")
        _meta()["method"] = "rv_intradia_multiventana_v2"

        ts = [pd.Timestamp(x) for x in b1["ts"][today]]
        return {
            "ticker": ticker,
            "window": window,
            "windows": wins,
            "session": str(ts[-1].date()) if ts else None,
            "t": [x.strftime("%H:%M") for x in ts],
            "price": [_clean(v) for v in close],
            "price_symbol": sym,
            "arv": arv,
            "rv": series,
            "warmup_points": warm,
            "iv": _clean(iv_atm),
            "hv": hv,
            "hv_hist": hv_hist,
            "zscore": {"intraday": z_intra, "hv20": z_hv},
            "state": {"intraday": rvol.state_from_z(z_intra["value"]) if z_intra else None,
                      "term": rvol.state_from_ratio(ratio), "term_ratio": _clean(ratio)},
            "summary": {
                "arv_last": _clean(last),
                "drift_change": _clean(change),       # puntos de vol en la última ventana
                "direction": direction,
                "spread_vs_iv": _clean(last - iv_atm) if iv_atm is not None else None,
                "window_minutes": window,
                "z_intraday": _clean(z_intra["value"]) if z_intra else None,
            },
        }

    try:
        return _cached(f"voldrift_ts:{ticker}:{window}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


@app.get("/api/vol_drift/{ticker}", dependencies=GATED)
def vol_drift(ticker: str):
    """ATM / call / put implied-vol term structure by expiry (DTE) plus the
    put-call skew — the Volatility (term structure) view."""
    ticker = ticker.upper().strip()

    def _compute():
        oc = _options(ticker)
        chain, spot = oc.chain, oc.spot
        df = exposures.iv_by_expiry(chain, spot)
        return {
            "ticker": ticker, "spot": _clean(spot),
            "dte": [int(x) for x in df["dte"]],
            "expiries": [pd.Timestamp(e).strftime("%Y-%m-%d") for e in df["expiry"]],
            "atm_iv": [_clean(v) for v in df["atm_iv"]],
            "call_iv": [_clean(v) for v in df["call_iv"]],
            "put_iv": [_clean(v) for v in df["put_iv"]],
            "skew": [_clean(v) for v in df["skew"]],
        }

    try:
        return _cached(f"voldrift:{ticker}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


@app.get("/api/vol_surface/{ticker}", dependencies=GATED)
def vol_surface(ticker: str, window: int = Query(18, ge=5, le=60)):
    """Implied vol on a strike × expiry grid — the Volatility Surface view."""
    ticker = ticker.upper().strip()

    def _compute():
        oc = _options(ticker)
        chain, spot = oc.chain, oc.spot
        grid = exposures.iv_surface(chain, spot, strike_window=window)
        wide = (grid.pivot(index="strike", columns="expiry", values="iv")
                .sort_index())
        wide = wide.reindex(sorted(wide.columns), axis=1)
        strikes = [float(s) for s in wide.index]
        expiries = [pd.Timestamp(c).strftime("%Y-%m-%d") for c in wide.columns]
        dte = timeutil.dte(wide.columns)   # días desde HOY (NY), no desde el 1.er vencimiento
        z = [[_clean(v) for v in row] for row in wide.to_numpy()]
        return {
            "ticker": ticker, "spot": _clean(spot),
            "strikes": strikes, "expiries": expiries, "dte": dte, "z": z,
        }

    try:
        return _cached(f"volsurf:{ticker}:{window}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


# ── Options Analytics (Entregable 6) ─────────────────────────────────────────
from profitlab import options_analytics as oa  # noqa: E402
from profitlab import snapshots as snapmod  # noqa: E402

SMILE_EXPIRIES = 8          # vencimientos de un snapshot (comparación histórica)
REF_OFFSETS = {"1d": pd.Timedelta(days=1), "1w": pd.Timedelta(days=7), "1m": pd.Timedelta(days=30)}


@app.get("/api/options/greeks/{ticker}", dependencies=GATED)
def options_greeks(ticker: str,
                   exp: int = Query(8, ge=1, le=12),
                   window: int = Query(24, ge=5, le=60),
                   convention: str = Query(None, description="oi_net (defecto) | dealer")):
    """Exposición de la cadena a Δ, Γ, Θ, ν, ρ, Vanna y Charm por strike ×
    vencimiento (USD, unidades en `units`), lado call y put por separado.
    Griegas BSM por contrato con su IV y T hasta las 16:00 NY; × OI × mult.
    Convención de signo como el DEX: oi_net (sin supuesto) o dealer (supuesto)."""
    ticker = ticker.upper().strip()
    conv = oa._conv(convention if isinstance(convention, str) else None)

    def _compute():
        oc = _options(ticker, max_expiries=exp)
        chain, spot = oc.chain, oc.spot
        if chain["oi"].fillna(0).sum() <= 0:
            raise RuntimeError("La cadena no trae open interest: no se puede calcular exposición.")
        asof = timeutil.now_utc()
        ctx = _ctx(spot, asof, conv)
        step = _strike_step(chain["strike"])
        lo, hi = spot - window * step, spot + window * step
        ks = chain.loc[(chain["strike"] >= lo) & (chain["strike"] <= hi), "strike"]
        width = _bucket_width(ks)
        if width:
            _meta()["strike_bucket"] = width
        g = oa.greek_grid(chain, ctx, conv, lo=lo, hi=hi, bucket=width)
        if len(g["strikes"]) < 3:
            raise RuntimeError("Datos insuficientes (pocos strikes con open interest).")
        m = _META.get()
        if m is not None:
            m["dex_convention"] = conv
            m["dex_convention_desc"] = oa.GREEK_CONVENTIONS[conv]
            m["method"] = "BSM por contrato (IV de la cadena, T a 16:00 NY, r=4,5 %) × OI × mult"
            if conv == "dealer":
                _meta_estimated("dealer_sign", oa.GREEK_CONVENTIONS[conv])
            imp = (m.get("chain") or {}).get("iv_imputed_pct")
            if imp:
                _meta_warn(f"{imp}% de los contratos sin IV real: usan la mediana de su vencimiento.")

        def _mat(x):
            return [[_clean(v) for v in row] for row in x]

        return {
            "ticker": ticker, "spot": _clean(spot), "asof": asof.isoformat(), "convention": conv,
            "strikes": g["strikes"], "expiries": g["expiries"], "dte": g["dte"],
            "units": oa.UNITS,
            "greeks": {k: {s: _mat(v[s]) for s in ("call", "put")} for k, v in g["greeks"].items()},
            "totals": {k: {s: _clean(x) for s, x in v.items()} for k, v in g["totals"].items()},
            "totals_by_expiry": {k: [_clean(x) for x in v] for k, v in g["totals_by_expiry"].items()},
            "cfd": _cfd_safe(oc.inst, oc.underlying),
        }

    try:
        return _cached(f"ogreeks:{ticker}:{exp}:{window}:{conv}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


def _smile_state(oc: "OptCtx", asof: pd.Timestamp) -> tuple[list, list, dict, dict]:
    ctx = _ctx(oc.spot, asof)
    smiles = oa.smile_by_expiry(oc.chain, ctx)
    term = oa.term_structure(smiles)
    cm = {f"{d}d": oa.constant_maturity(smiles, d) for d in (7, 30)}
    tot = oa.greek_grid(oc.chain, ctx, "oi_net")["totals"]
    return smiles, term, cm, tot


def _capture(ticker: str, oc: "OptCtx", asof: pd.Timestamp, smiles, cm, tot, source: str) -> bool:
    """Guarda un snapshot si toca (como mucho uno cada N min con el mercado abierto)."""
    try:
        if not smiles or not snapmod.due(ticker, asof):
            return False
        snapmod.store().save(ticker, oc.underlying, asof.isoformat(), source, float(oc.spot),
                             snapmod.summary(smiles, cm, tot), snapmod.compact(smiles, cm, tot))
        return True
    except Exception as e:  # noqa: BLE001 — guardar nunca rompe la vista
        _meta_warn(f"No se pudo guardar el snapshot histórico: {safe_err(e, 80)}")
        return False


def _reference(ticker: str, ref: str, asof: pd.Timestamp) -> dict | None:
    """Snapshot GUARDADO más reciente tomado antes de ahora − ref. Nada se reconstruye."""
    if ref not in REF_OFFSETS or snapmod.store() is None:
        return None
    target = asof - REF_OFFSETS[ref]
    snap = snapmod.store().nearest(ticker, target.isoformat())
    if snap is None:
        return {"ref": ref, "found": False,
                "message": "Sin histórico guardado para esa fecha: los snapshots se guardan "
                           "desde que se activó esta vista."}
    lag_h = (target - pd.Timestamp(snap["taken_at"])).total_seconds() / 3600
    return {"ref": ref, "found": True, "taken_at": snap["taken_at"], "spot": snap["spot"],
            "underlying": snap["underlying"], "lag_hours": round(lag_h, 1),
            "expiries": snap["payload"].get("expiries", [])}


def _cd(d: dict) -> dict:
    return {k: (_clean(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v)
            for k, v in d.items()}


@app.get("/api/options/smile/{ticker}", dependencies=GATED)
def options_smile(ticker: str,
                  exp: int = Query(SMILE_EXPIRIES, ge=1, le=12),
                  ref: str = Query("none", description="none | 1d | 1w | 1m")):
    """Smile OTM por vencimiento (IV vs ln(K/F) y vs delta), skew (RR/BF 25Δ y
    10Δ), estructura temporal con vol forward, métricas a 7 y 30 días y la
    comparación con un snapshot GUARDADO de hace `ref` (si existe)."""
    ticker = ticker.upper().strip()
    ref = ref if isinstance(ref, str) and ref in REF_OFFSETS else "none"
    exp = exp if isinstance(exp, int) else SMILE_EXPIRIES

    def _compute():
        oc = _options(ticker, max_expiries=exp, strike_pct=0.2, monthlies=3, need_vendor_iv=True)
        asof = timeutil.now_utc()
        smiles, term, cm, tot = _smile_state(oc, asof)
        if not smiles:
            raise RuntimeError("Datos insuficientes: ningún vencimiento tiene 3 o más contratos "
                               "fuera del dinero con IV real.")
        m = _META.get()
        if m is not None:
            m["method"] = ("Smile OTM respecto al forward (paridad put-call o carry), solo IV real; "
                           "RR/BF interpolados en delta sin extrapolar")
            n_carry = sum(1 for s in smiles if s["forward_source"] == "carry")
            if n_carry:
                _meta_estimated("forward", f"{n_carry} vencimiento(s) sin cotizaciones bid/ask: "
                                           "F = S·e^((r−q)T) con r = 4,5 %")
        saved = _capture(ticker, oc, asof, smiles, cm, tot, "view") if exp >= SMILE_EXPIRIES else False
        hist = []
        if snapmod.store() is not None:
            since = (asof - pd.Timedelta(days=90)).isoformat()
            hist = [{"taken_at": h["taken_at"], "spot": h["spot"], **h["summary"]}
                    for h in snapmod.store().list(ticker, since, with_payload=False)]
        return {
            "ticker": ticker, "spot": _clean(oc.spot), "asof": asof.isoformat(),
            "smiles": [{**_cd({k: v for k, v in s.items() if k != "points"}),
                        "points": {k: [x if isinstance(x, str) else _clean(x) for x in v]
                                   for k, v in s["points"].items()}} for s in smiles],
            "term": [_cd(t) for t in term], "cm": cm,
            "reference": _reference(ticker, ref, asof),
            "history": hist, "snapshot_saved": saved,
            # Puntos descartados del smile por pico (Hampel) — precios viejos o erróneos.
            "filtered_outliers": int(sum(s.get("outliers", 0) for s in smiles)),
            "snapshots_enabled": snapmod.enabled(),
            "cfd": _cfd_safe(oc.inst, oc.underlying),
        }

    try:
        return _cached(f"osmile:{ticker}:{exp}:{ref}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


# Captura programada: con PROFITLAB_SNAPSHOT_TICKERS (p. ej. "QQQ,SPY,NAS100")
# un hilo guarda un snapshot por ticker cada PROFITLAB_SNAPSHOT_MIN_GAP_MIN
# minutos con el mercado abierto, aunque nadie tenga la vista abierta.
def _snapshot_loop():
    import logging
    log = logging.getLogger("profitlab.snapshots")
    while True:
        tickers = [t.strip().upper() for t in
                   os.environ.get("PROFITLAB_SNAPSHOT_TICKERS", "").split(",") if t.strip()]
        for t in tickers:
            try:
                if snapmod.due(t, timeutil.now_utc()):
                    _CACHE.pop(f"osmile:{t}:{SMILE_EXPIRIES}:none", None)
                    options_smile(t, exp=SMILE_EXPIRIES, ref="none")
            except Exception as e:  # noqa: BLE001
                log.warning("snapshot %s: %s", t, safe_err(e, 120))
        time.sleep(60)


if os.environ.get("PROFITLAB_SNAPSHOT_TICKERS", "").strip() and snapmod.enabled():
    threading.Thread(target=_snapshot_loop, name="snapshots", daemon=True).start()


# ── Order Flow (Entregable 7) — versión gratuita, ESTIMADA ───────────────────
from profitlab import orderflow as ofmod  # noqa: E402

OF_BUCKETS = {5, 15, 30}


@app.get("/api/orderflow/{ticker}", dependencies=GATED)
def orderflow(ticker: str,
              bucket: int = Query(5, description="minutos por columna del footprint: 5 | 15 | 30"),
              ratio: float = Query(3.0, ge=1.5, le=10.0)):
    """Order flow ESTIMADO de la última sesión regular con velas REALES de 1 min
    (gratis): compra/venta por Bulk Volume Classification, CVD de la sesión,
    footprint por tramo × precio, imbalances (y apilados) y divergencia precio/CVD.
    La σ de BVC usa solo velas anteriores (arranca con la sesión previa)."""
    ticker = ticker.upper().strip()
    bucket = bucket if isinstance(bucket, int) and bucket in OF_BUCKETS else 5
    ratio = float(ratio) if isinstance(ratio, (int, float)) else 3.0

    def _compute():
        inst = instruments.resolve(ticker)
        sym = inst.bars
        if not sym:
            raise RuntimeError(f"{inst.symbol} no tiene un subyacente con volumen: no hay order flow.")
        m = _META.get()
        if m is not None:
            m["instrument"] = inst.to_dict()
            m["bars_symbol"] = sym
            m["bars_interval"] = "1m"
            m["method"] = ofmod.METHOD
        if inst.proxy:
            _meta_notice(inst.note)
        _meta_estimated("order_flow", ofmod.METHOD)
        raw = _intraday_bars_fallback(sym, interval="1m", period="5d")
        if raw is None or not len(raw):
            raise RuntimeError(f"Sin velas de 1 min para {sym}.")
        bars = _rth(_clean_bars(raw))
        if not len(bars):
            raise RuntimeError(f"Sin velas de sesión regular para {sym}.")
        if m is not None and m.get("bars_source"):
            m["vendor"] = m["bars_source"]                   # las velas son la única fuente aquí
        days = pd.to_datetime(bars["ts"]).dt.normalize()
        keep = sorted(days.unique())[-2:]                    # sesión previa = calentamiento de σ
        bars = bars[days.isin(keep)].reset_index(drop=True)
        cls = ofmod.classify(bars)
        last = pd.to_datetime(cls["ts"]).dt.normalize() == keep[-1]
        ses = cls[last].reset_index(drop=True)
        if len(ses) < 5 or float(ses["volume"].sum()) <= 0:
            raise RuntimeError(f"Sin volumen en la sesión de {sym} todavía.")
        _check_fresh(ses)
        if not bool(ses["warm"].all()):
            _meta_warn(f"{int((~ses['warm']).sum())} velas sin σ previa suficiente: reparto 50/50.")
        fp = ofmod.footprint(ses, bucket)
        imb, stacked = ofmod.imbalances(fp, ratio=ratio)
        tstr = lambda t: pd.Timestamp(t).strftime("%Y-%m-%dT%H:%M:%S")  # noqa: E731 — hora NY

        def col(name):
            return [_clean(x) for x in ses[name].to_numpy(dtype=float)]

        tot_b, tot_s = float(ses["buy"].sum()), float(ses["sell"].sum())
        return {
            "ticker": ticker, "symbol": sym, "session": pd.Timestamp(keep[-1]).strftime("%Y-%m-%d"),
            "method": "bvc", "method_note": ofmod.METHOD, "real_feed_note": ofmod.REAL_FEED_NOTE,
            "bars": {"t": [tstr(t) for t in ses["ts"]], "open": col("open"), "high": col("high"),
                     "low": col("low"), "close": col("close"), "volume": col("volume"),
                     "buy": col("buy"), "sell": col("sell"), "delta": col("delta"), "cvd": col("cvd")},
            "footprint": {"bucket_min": fp["bucket_min"], "tick": fp["tick"],
                          "times": [tstr(t) for t in fp["times"]], "prices": fp["prices"],
                          "buy": [[round(float(x), 1) for x in row] for row in fp["buy"]],
                          "sell": [[round(float(x), 1) for x in row] for row in fp["sell"]]},
            "imbalances": [{**r, "t": tstr(r["t"])} for r in imb],
            "stacked": [{**r, "t": tstr(r["t"])} for r in stacked],
            "totals": {"buy": tot_b, "sell": tot_s, "delta": tot_b - tot_s, "volume": tot_b + tot_s,
                       "buy_share": tot_b / (tot_b + tot_s) if tot_b + tot_s else None,
                       "cvd_last": _clean(ses["cvd"].iloc[-1]), "last": _clean(ses["close"].iloc[-1])},
            "divergence": ofmod.divergence(ses),
            "ratio": ratio,
            "cfd": _cfd_safe(inst, sym),
        }

    try:
        return _cached(f"oflow:{ticker}:{bucket}:{ratio}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))


# ── Quant Analytics Engine (Entregable 8) ────────────────────────────────────
from profitlab import quant_engine as qe  # noqa: E402

QE_PERIODS = {"1y", "2y", "5y"}


def _quant_symbol(ticker: str) -> tuple[str, "instruments.Instrument"]:
    """Precio que ve el trader: el índice/futuro de referencia (D3) si existe
    (NAS100 → ^NDX), si no el subyacente con barras."""
    inst = instruments.resolve(ticker)
    return (inst.ref or inst.bars or inst.options), inst


_QE_CLOSES: dict = {}       # (símbolo, periodo) → (hora, serie): los cierres diarios cambian 1 vez al día
_QE_TTL = 1800.0


def _quant_closes(sym: str, period: str) -> pd.Series:
    """Cierres diarios REALES (Massive → yfinance), índice = fecha. La vela de
    hoy se quita mientras la sesión no ha cerrado (no es un cierre)."""
    hit = _QE_CLOSES.get((sym, period))
    if hit and time.time() - hit[0] < _QE_TTL:
        ser = hit[1]
    else:
        ser = _quant_download(sym, period)
        _QE_CLOSES[(sym, period)] = (time.time(), ser)
        if len(_QE_CLOSES) > 200:
            _QE_CLOSES.pop(next(iter(_QE_CLOSES)))
    now = timeutil.now_utc()
    if len(ser) and ser.index[-1] == timeutil.today_ny(now) and not timeutil.after_close_ny(now):
        src = ser.attrs.get("source")
        ser = ser.iloc[:-1].copy()
        ser.attrs.update({"source": src, "today_excluded": True})
    return ser


def _quant_download(sym: str, period: str) -> pd.Series:
    """Cierres diarios y su fuente REAL (en `attrs['source']`): Massive si su
    plan los da; si no (o índices ^/futuros =), yfinance."""
    from profitlab.data import yfinance as _yf
    ser, src = None, None
    if not (sym.startswith("^") or "=" in sym):
        try:
            ser, src = pdata.price_history(sym, period=period, interval="1d"), pdata.vendor_name()
        except Exception:  # noqa: BLE001 — el plan de opciones no da acciones
            ser = None
    if ser is None or not len(ser):
        ser, src = _yf.price_history(sym, period=period, interval="1d"), "yfinance"
    if ser is None or not len(ser):
        raise RuntimeError(f"Sin histórico diario para {sym}.")
    idx = pd.to_datetime(ser.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_convert(MARKET_TZ).tz_localize(None)
    ser = pd.Series(ser.to_numpy(dtype=float), index=idx.normalize()).sort_index()
    ser = ser[~ser.index.duplicated(keep="last")].copy()
    ser.attrs["source"] = src
    return ser


@app.get("/api/quant/stats/{ticker}", dependencies=GATED)
def quant_stats(ticker: str,
                period: str = Query("5y", description="1y | 2y | 5y"),
                benchmark: str = Query("SPY", max_length=12)):
    """Estadística de rendimientos, rendimiento buy & hold, regímenes de
    volatilidad y tendencia con su rendimiento futuro condicionado, beta/correlación
    frente al benchmark, drawdown y estacionalidad. Solo cierres diarios reales."""
    ticker = ticker.upper().strip()
    period = period if isinstance(period, str) and period in QE_PERIODS else "5y"
    bench = (benchmark if isinstance(benchmark, str) else "SPY").upper().strip() or "SPY"

    def _compute():
        sym, inst = _quant_symbol(ticker)
        m = _META.get()
        if m is not None:
            m["instrument"] = inst.to_dict()
            m["bars_symbol"] = sym
            m["bars_interval"] = "1d"
            m["method"] = "Cierres diarios; rendimientos log (estadística) y simples (rendimiento, beta); 252 sesiones/año"
        close = _quant_closes(sym, period)
        if m is not None:
            # Cierres diarios: la fuente real y sin el retraso intradía del plan de opciones.
            m["vendor"] = close.attrs.get("source") or m.get("vendor")
            m["bars_source"] = m["vendor"]
            m["data_delay_min"] = 0
        if len(close) < 60:
            raise RuntimeError(f"Datos insuficientes: {len(close)} cierres de {sym} (mínimo 60).")
        try:
            bclose = _quant_closes(bench, period) if bench != sym else close
        except Exception as e:  # noqa: BLE001 — sin benchmark sigue lo demás
            bclose = None
            _meta_warn(f"Sin benchmark {bench}: {safe_err(e, 80)}")
        stats = qe.describe(close)
        perf = qe.performance(close)
        dd = qe.drawdown(close)
        ro = qe.rolling(close, bclose)
        reg = qe.regimes(close)
        if reg["vol"].notna().sum() == 0:
            _meta_warn("Régimen de volatilidad sin calcular: necesita ≥ 1 año de historia (elige 2y o 5y).")
        if reg["trend"].notna().sum() == 0:
            _meta_warn("Régimen de tendencia sin calcular: necesita ≥ 220 sesiones.")
        last = reg.iloc[-1]

        def c(v):
            return _clean(v) if not isinstance(v, (pd.Timestamp, str)) else (
                v.strftime("%Y-%m-%d") if isinstance(v, pd.Timestamp) else v)

        def col(s):
            return [_clean(x) for x in s.to_numpy(dtype=float)]

        return {
            "ticker": ticker, "symbol": sym, "benchmark": bench if bclose is not None else None,
            "period": period, "start": close.index[0].strftime("%Y-%m-%d"), "end": close.index[-1].strftime("%Y-%m-%d"),
            "last": _clean(close.iloc[-1]),
            "today_excluded": bool(close.attrs.get("today_excluded")),
            "stats": {k: ([_clean(x) for x in v] if isinstance(v, list) else c(v)) for k, v in stats.items()},
            "performance": {k: c(v) for k, v in perf.items()},
            "drawdown": {k: c(v) for k, v in dd.items() if k != "series"},
            "regime": {
                "current": {"vol": last["vol"], "trend": last["trend"], "hv20": _clean(last["hv20"]),
                            "hv_pct": _clean(last["hv_pct"]), "sma200": _clean(last["sma200"]), "sma50": _clean(last["sma50"])},
                "share": qe.regime_share(reg),
                "conditional": [{k: (_clean(v) if isinstance(v, float) else v) for k, v in r.items()}
                                for r in qe.conditional_forward(reg)],
            },
            "series": {
                "date": [d.strftime("%Y-%m-%d") for d in close.index],
                "close": col(close), "drawdown": col(dd["series"]),
                "vol20": col(ro["vol"]), "sharpe63": col(ro["sharpe"]),
                "beta": col(ro["beta"]) if "beta" in ro else None,
                "corr": col(ro["corr"]) if "corr" in ro else None,
                "sma200": col(reg["sma200"]), "sma50": col(reg["sma50"]),
                "vol_regime": [v if isinstance(v, str) else None for v in reg["vol"]],
                "trend_regime": [v if isinstance(v, str) else None for v in reg["trend"]],
            },
            "histogram": qe.histogram(close),
            "seasonality": {k: [{kk: (_clean(vv) if isinstance(vv, float) else vv) for kk, vv in r.items()} for r in rows]
                            for k, rows in qe.seasonality(close).items()},
            "cfd": None,
        }

    try:
        return _cached(f"qstats:{ticker}:{period}:{bench}", _compute)
    except Exception as e:
        raise HTTPException(status_code=502, detail=safe_err(e))
