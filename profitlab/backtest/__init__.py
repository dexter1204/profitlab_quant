"""Backtesting del Trading Terminal: motor PROPIO sobre el historial de ProfitLab.

No depende de lo que se ve en el gráfico ni ejecuta código del usuario: la
estrategia es JSON declarativo (spec.py), los indicadores son numpy causales
(indicators.py), la ejecución es determinista y sin look-ahead (engine.py), el
tamaño replica el motor de lotaje del Aula (sizing.py) y las métricas están en
metrics.py. Las reglas y supuestos están en la cabecera de cada módulo y en
docs/terminal/backtesting.md.

    run(rows, inst, req, tf_seconds, partial) → respuesta JSON del endpoint

`rows` son velas del motor de datos (terminal_data.get_bars): la API nunca
recibe precios del cliente.
"""

from __future__ import annotations

import time
from typing import Optional

import numpy as np

from .engine import Account, BacktestLimit, Bars, Costs, SimResult, build_signals, simulate
from .metrics import summarize
from .sizing import ACCOUNT_CCY, Converter, conversion_mode, default_spec, with_overrides
from .spec import RunRequest, SpecError, Strategy, parse_request, parse_strategy
from .templates import templates

__all__ = ["run", "parse_request", "parse_strategy", "templates", "SpecError", "BacktestLimit", "RunRequest",
           "Bars", "simulate", "build_signals", "summarize", "MIN_BARS", "MAX_TRADES_OUT"]

MIN_BARS = 30            # velas mínimas en el tramo operado
MAX_TRADES_OUT = 3000    # operaciones devueltas (las métricas usan todas)
MIN_TRADES = 30          # por debajo: aviso de muestra pequeña
MIN_TRADES_OOS = 10
TRADES_PER_PARAM = 10

ASSUMPTIONS = [
    "Señal con la vela cerrada; la orden se ejecuta a la apertura de la vela siguiente (sin mirar el futuro).",
    "Stop y objetivo se comprueban con el máximo y el mínimo de cada vela; si la vela abre más allá, se sale a la apertura.",
    "Si stop y objetivo caben en la misma vela, se asume que saltó el stop primero (regla conservadora).",
    "Las velas son precio medio: comprar paga medio spread más el deslizamiento; vender, lo mismo hacia abajo. El objetivo (orden limitada) no tiene deslizamiento.",
    "La comisión por lote es de ida y vuelta, en USD, y se cobra al cerrar.",
    "Distancias de stop y objetivo medidas desde el precio de entrada con costes; una salida limpia por stop es −1 R.",
    "Tamaño por riesgo sobre el capital realizado; el volumen se ajusta hacia abajo al step y, si queda bajo el mínimo, la operación no se toma.",
    "El trailing se recalcula con la vela cerrada y rige desde la siguiente; solo se mueve a favor.",
    "Una posición a la vez; la señal contraria cierra y da la vuelta. Al final del periodo se cierra la posición abierta al último cierre.",
    "Cuenta en USD. Sin swaps/financiación nocturna, sin dividendos y sin límites de margen.",
]


def _r(x, nd: int):
    return None if x is None else round(float(x), nd)


def _split_index(b: Bars, start: int, n: int, oos: Optional[dict]) -> Optional[int]:
    if not oos:
        return None
    if oos["mode"] == "pct":
        k = start + int(round((n - start) * (1 - oos["value"] / 100.0)))
    else:
        k = int(np.searchsorted(b.t, oos["value"], side="left"))
    if k <= start + 1 or k >= n - 1:
        raise SpecError("oos: el corte deja uno de los tramos vacío. Elige otra fecha o porcentaje.")
    return k


def _trades_out(sim: SimResult, b: Bars, dec: int, offset: int) -> list[dict]:
    out = []
    for k, t in enumerate(sim.trades):
        ei, xi = t["entry_index"], t["exit_index"]
        out.append({
            "id": k + 1, "side": t["side"],
            "entry_time": int(b.t[ei]), "entry_index": ei - offset, "entry_price": _r(t["entry_price"], dec),
            "exit_time": int(b.t[xi]), "exit_index": xi - offset, "exit_price": _r(t["exit_price"], dec),
            "exit_at": t["exit_at"], "reason": t["reason"],
            "sl": _r(t["sl"], dec), "tp": _r(t["tp"], dec), "sl_final": _r(t["sl_final"], dec),
            "lots": t["lots"], "units": _r(t["units"], 6),
            "pnl": _r(t["pnl"], 2), "pnl_pct": _r(t["pnl_pct"], 4), "r": _r(t["r"], 3), "risk": _r(t["risk"], 2),
            "commission": _r(t["commission"], 2),
            "mfe": _r(t["mfe"], dec), "mae": _r(t["mae"], dec), "mfe_r": _r(t["mfe_r"], 3), "mae_r": _r(t["mae_r"], 3),
            "bars": t["bars"], "capped": t["capped"],
            "stops": [[i - offset, _r(p, dec)] for i, p in t["stops"]],
        })
    return out


def _metrics(sim: SimResult, b: Bars, capital: float, ann_days: int, daily_ok: bool) -> dict:
    times = b.t[sim.start:sim.end]
    m = summarize(sim.trades, sim.equity, times, capital, ann_days, daily_ok,
                  bars_in_pos=sum(t["bars"] for t in sim.trades))
    m["from"] = int(times[0]) if len(times) else None
    m["to"] = int(times[-1]) if len(times) else None
    m["bars"] = int(len(times))
    m["skipped_min_volume"] = sim.skipped_min
    m["skipped_no_data"] = sim.skipped_nodata
    for k in ("net_profit", "final_equity", "max_drawdown", "gross_profit", "gross_loss", "avg_win", "avg_loss",
              "expectancy", "commission"):
        m[k] = _r(m[k], 2)
    for k in ("return_pct", "max_drawdown_pct", "profit_factor", "win_rate", "expectancy_r", "sharpe", "avg_bars", "exposure_pct"):
        m[k] = _r(m[k], 4 if k != "sharpe" else 3)
    return m


def run(rows: list[dict], inst: dict, req: RunRequest, tf_seconds: int, partial: bool = False,
        max_seconds: float = 5.0) -> dict:
    """Ejecuta el backtest completo (tramo total, dentro/fuera de muestra y walk-forward)."""
    deadline = time.perf_counter() + max_seconds
    strat: Strategy = req.strategy
    has_vwap = any(i["type"] == "vwap" for i in strat.indicators)
    if has_vwap and not inst.get("hasVolume"):
        raise SpecError("VWAP necesita volumen real y este instrumento no lo tiene.")
    if has_vwap and tf_seconds >= 86400:
        raise SpecError("VWAP es de sesión: úsalo en temporalidades intradía.")

    # Datos: hasta `to` (incluido ese día); el tramo operado empieza en `from` y lo
    # anterior solo calienta indicadores.
    if req.date_to is not None:
        rows = [r for r in rows if int(r["time"]) < req.date_to + 86400]
    b = Bars.from_rows(rows)
    n = len(b)
    start = int(np.searchsorted(b.t, req.date_from, side="left")) if req.date_from is not None else 0
    if n - start < MIN_BARS:
        raise SpecError(f"Muy pocas velas en el periodo ({max(0, n - start)}; mínimo {MIN_BARS}). Amplía el periodo o baja de temporalidad.")

    # Especificación del contrato y conversión a USD.
    spec = with_overrides(default_spec(inst["symbol"], inst.get("cls", ""), int(inst.get("decimals", 2))), **req.contract)
    missing = [k for k, v in (("contract", spec.contract), ("vol_min", spec.vol_min), ("vol_step", spec.vol_step)) if not v]
    if missing:
        raise SpecError(f"contract: indica el tamaño de contrato, el volumen mínimo y el step de tu broker para "
                        f"{inst['symbol']} (no hay un estándar de mercado).")
    mode = conversion_mode(spec)
    if mode == "rate" and not req.quote_to_account:
        raise SpecError(f"quote_to_account: indica cuánto vale 1 {spec.quote} en USD.")
    conv = Converter(mode, req.quote_to_account)
    acc = Account(req.capital, req.sizing, spec, conv, Costs(req.spread, req.commission_per_lot, req.slippage))

    sig = build_signals(b, strat)
    ann_days = 365 if inst.get("session") == "24x7" else 252
    daily_ok = tf_seconds <= 86400

    full = simulate(b, sig, strat, acc, start, n, deadline)
    out_full = _metrics(full, b, req.capital, ann_days, daily_ok)

    split = _split_index(b, start, n, req.oos)
    segments = None
    if split is not None:
        ins = simulate(b, sig, strat, acc, start, split, deadline, end_reason="fin del tramo")
        oos = simulate(b, sig, strat, acc, split, n, deadline)
        segments = {"split_time": int(b.t[split]), "split_index": split - start,
                    "in_sample": _metrics(ins, b, req.capital, ann_days, daily_ok),
                    "out_of_sample": _metrics(oos, b, req.capital, ann_days, daily_ok)}

    wf = None
    if req.walk_forward:
        k = req.walk_forward
        edges = [start + int(round((n - start) * j / k)) for j in range(k + 1)]
        if min(edges[j + 1] - edges[j] for j in range(k)) < MIN_BARS:
            raise SpecError(f"walk_forward: con {k} tramos quedan menos de {MIN_BARS} velas por tramo.")
        folds = []
        for j in range(k):
            sim = simulate(b, sig, strat, acc, edges[j], edges[j + 1], deadline,
                           end_reason="fin del tramo" if j < k - 1 else "fin de datos")
            m = _metrics(sim, b, req.capital, ann_days, daily_ok)
            folds.append({key: m[key] for key in ("from", "to", "bars", "trades", "net_profit", "return_pct",
                                                    "max_drawdown_pct", "profit_factor", "win_rate", "expectancy_r")})
        positive = sum(1 for f in folds if (f["net_profit"] or 0) > 0)
        wf = {"folds": folds, "positive": positive, "total": k}

    trades = _trades_out(full, b, spec.decimals, start)
    truncated = len(trades) > MAX_TRADES_OUT
    if truncated:
        trades = trades[-MAX_TRADES_OUT:]

    return {
        "symbol": inst["symbol"], "tf": req.tf,
        "data": {
            "from": int(b.t[start]), "to": int(b.t[-1]), "bars": n - start, "warmup_bars": start,
            "first_available": int(b.t[0]), "partial": bool(partial),
        },
        "strategy": strat.public(),
        "account": {"currency": ACCOUNT_CCY, "capital": req.capital, "sizing": req.sizing,
                    "costs": {"spread": req.spread, "commission_per_lot": req.commission_per_lot, "slippage": req.slippage},
                    "spec": spec.public(), "conversion": mode, "quote_to_account": req.quote_to_account},
        "metrics": out_full,
        "segments": segments,
        "walk_forward": wf,
        "trades": trades,
        "trades_truncated": truncated,
        "timeline": {
            "t": [int(x) for x in b.t[start:]],
            "c": [_r(x, spec.decimals) for x in b.c[start:]],
            "eq": [_r(x, 2) for x in full.equity],
        },
        "warnings": warnings(out_full, segments, wf, strat, req, full, partial, mode, b, start),
        "assumptions": ASSUMPTIONS,
    }


def warnings(m: dict, seg: Optional[dict], wf: Optional[dict], strat: Strategy, req: RunRequest,
             full: SimResult, partial: bool, mode: str, b: Bars, start: int) -> list[dict]:
    w: list[dict] = []
    n = m["trades"]

    def add(level: str, code: str, text: str) -> None:
        w.append({"level": level, "code": code, "text": text})

    if n == 0:
        add("warn", "no_trades", "Ninguna operación en el periodo: revisa las condiciones de entrada.")
    elif n < MIN_TRADES:
        add("warn", "few_trades", f"Solo {n} operaciones: muestra pequeña, los resultados no son estadísticamente "
                                  f"fiables (orientativo: al menos {MIN_TRADES}).")
    p = strat.n_params
    if n and p and n < TRADES_PER_PARAM * p:
        add("warn", "many_params", f"{p} parámetros para {n} operaciones (menos de {TRADES_PER_PARAM} por parámetro): "
                                   "riesgo de sobreoptimización.")
    if seg:
        i_m, o_m = seg["in_sample"], seg["out_of_sample"]
        if o_m["trades"] < MIN_TRADES_OOS:
            add("warn", "few_trades_oos", f"Solo {o_m['trades']} operaciones fuera de muestra: la validación es débil.")
        i_e = i_m["expectancy_r"] if i_m["expectancy_r"] is not None else i_m["expectancy"]
        o_e = o_m["expectancy_r"] if o_m["expectancy_r"] is not None else o_m["expectancy"]
        if i_e is not None and o_e is not None and i_e > 0 and o_e <= 0:
            add("warn", "oos_degradation", "Gana dentro de muestra pero no fuera: posible sobreajuste al periodo de prueba.")
        elif (i_m["profit_factor"] or 0) > 1 and o_m["profit_factor"] is not None and o_m["profit_factor"] < 1:
            add("warn", "oos_degradation", "El profit factor cae por debajo de 1 fuera de muestra.")
    else:
        add("info", "no_oos", "Sin validación fuera de muestra: reserva un tramo final (p. ej. el 30 %) para comprobar "
                              "la estrategia con datos que no ha visto.")
    if wf and wf["positive"] * 2 < wf["total"]:
        add("warn", "wf_unstable", f"Walk-forward: solo {wf['positive']} de {wf['total']} tramos acaban en positivo.")
    if full.skipped_min:
        add("warn", "below_min_volume", f"{full.skipped_min} señales no se operaron: con ese riesgo el volumen quedaba "
                                        "por debajo del mínimo del broker.")
    if full.skipped_nodata:
        add("info", "no_stop_data", f"{full.skipped_nodata} señales sin dato para el stop/objetivo (ATR aún en calentamiento).")
    if full.capped:
        add("info", "capped", f"{full.capped} operaciones limitadas al volumen máximo por orden.")
    if full.broke:
        add("warn", "broke", "La cuenta se quedó sin capital: se dejaron de abrir operaciones.")
    if partial:
        add("info", "partial_history", "Historial limitado en esta temporalidad: el periodo probado es el disponible "
                                       "(ver «Datos usados»).")
    if req.spread == 0 and req.commission_per_lot == 0 and req.slippage == 0:
        add("info", "no_costs", "Sin costes: añade spread, comisión o deslizamiento realistas; sin ellos el resultado es optimista.")
    if mode == "rate":
        add("info", "fixed_rate", f"Conversión a USD con un tipo de cambio fijo ({req.quote_to_account:g}) en todo el periodo.")
    if m["sharpe"] is None and m.get("sharpe_note"):
        add("info", "no_sharpe", "Sharpe no disponible: " + m["sharpe_note"])
    return w
