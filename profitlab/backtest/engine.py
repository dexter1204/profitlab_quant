"""Backtesting · motor de ejecución (determinista, sin look-ahead).

Reglas de ejecución (documentadas también en docs/terminal/backtesting.md):

  1. SEÑAL AL CIERRE, ORDEN A LA APERTURA SIGUIENTE. Las condiciones se
     evalúan con la vela t ya cerrada (indicadores causales: solo velas ≤ t) y
     la orden se ejecuta a la APERTURA de t+1. Nunca se entra al cierre de la
     vela que genera la señal. Lo mismo para la salida por señal, la señal
     contraria (da la vuelta) y la salida por tiempo.
  2. STOP Y OBJETIVO INTRAVELA con máximo/mínimo de cada vela, sobre el precio
     medio de las velas. Primero la APERTURA: si abre ya más allá del stop (o
     del objetivo) por un hueco, se sale a la apertura. Si en la misma vela se
     alcanzan stop y objetivo no se sabe qué pasó antes → REGLA CONSERVADORA:
     gana el STOP.
  3. COSTES. Las velas son precio medio. Compra = precio + spread/2 +
     deslizamiento; venta = precio − spread/2 − deslizamiento. El objetivo es
     una orden limitada: sin deslizamiento (sí paga medio spread). La comisión
     por lote es de ida y vuelta, en USD, y se cobra al cerrar.
  4. DISTANCIAS desde el precio de ENTRADA (ya con costes). El riesgo por
     unidad es la distancia del stop + medio spread + deslizamiento (lo que se
     pierde si salta), así una salida limpia por stop es exactamente −1 R.
  5. TAMAÑO por riesgo: % del capital REALIZADO (cerrado) en la vela de la
     entrada → lotes con el motor de lotaje (step hacia abajo; si queda bajo el
     mínimo la operación se omite y se cuenta).
  6. TRAILING: con la vela t cerrada se actualiza el extremo favorable
     (máximo en largos, mínimo en cortos) y el nuevo stop; solo se mueve a
     favor y rige desde la vela t+1 (dentro de una vela no se sabe el orden).
  7. Una posición a la vez. Si en la misma vela salen señal larga y corta, no
     se entra (conflicto). Al final del tramo, la posición abierta se cierra
     al cierre de la última vela («fin de datos»).
  8. Curva de equity: capital realizado + valor de LIQUIDACIÓN de la posición
     al cierre de cada vela (con medio spread, deslizamiento y comisión).
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from . import indicators as ti
from .sizing import ContractSpec, Converter, size_by_risk, size_fixed
from .spec import INDICATOR_TYPES, Strategy


class BacktestLimit(RuntimeError):
    """Se superó el tiempo de cálculo permitido."""


# ════════════════════════════════════════════════════════════════════════════
# Señales
# ════════════════════════════════════════════════════════════════════════════
@dataclass
class Bars:
    t: np.ndarray
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray  # noqa: E741
    c: np.ndarray
    v: np.ndarray

    def __len__(self) -> int:
        return len(self.t)

    @classmethod
    def from_rows(cls, rows: list[dict]) -> "Bars":
        a = lambda k: np.asarray([float(r[k]) for r in rows], dtype=float)  # noqa: E731
        return cls(np.asarray([int(r["time"]) for r in rows], dtype=np.int64), a("open"), a("high"), a("low"),
                   a("close"), np.asarray([float(r.get("volume") or 0.0) for r in rows], dtype=float))


def compute_indicators(b: Bars, strat: Strategy) -> dict[str, dict[str, np.ndarray]]:
    out: dict[str, dict[str, np.ndarray]] = {}
    for ind in strat.indicators:
        typ = ind["type"]
        src = ti.source(b.o, b.h, b.l, b.c, ind.get("source", "close"))
        if typ == "sma":
            r = {"value": ti.sma(src, ind["length"])}
        elif typ == "ema":
            r = {"value": ti.ema(src, ind["length"])}
        elif typ == "rsi":
            r = {"value": ti.rsi(src, ind["length"])}
        elif typ == "atr":
            r = {"value": ti.atr(b.h, b.l, b.c, ind["length"])}
        elif typ == "macd":
            r = ti.macd(src, ind["fast"], ind["slow"], ind["signal"])
        elif typ == "bollinger":
            r = ti.bollinger(src, ind["length"], ind["mult"])
        elif typ == "donchian":
            r = ti.donchian(b.h, b.l, ind["length"])
        elif typ == "vwap":
            r = {"value": ti.vwap(b.t, src, b.v)}
        else:  # pragma: no cover — spec ya lo impide
            raise ValueError(typ)
        assert set(r) == set(INDICATOR_TYPES[typ][1])
        out[ind["id"]] = r
    return out


def _shift(x: np.ndarray, k: int) -> np.ndarray:
    """x desplazada k velas hacia ATRÁS (valor de t−k en t). Nunca hacia delante."""
    if k <= 0:
        return x
    out = np.full(len(x), np.nan)
    if k < len(x):
        out[k:] = x[:-k]
    return out


def _operand(op: dict, b: Bars, inds: dict) -> np.ndarray:
    if "value" in op:
        return np.full(len(b), float(op["value"]))
    if "price" in op:
        x = ti.source(b.o, b.h, b.l, b.c, op["price"])
    else:
        x = inds[op["ind"]][op["line"]]
    return _shift(np.asarray(x, dtype=float), int(op.get("offset", 0)))


def rule_mask(rule: dict, b: Bars, inds: dict) -> np.ndarray:
    L, R = _operand(rule["left"], b, inds), _operand(rule["right"], b, inds)
    op = rule["op"]
    with np.errstate(invalid="ignore"):
        if op == ">":
            return L > R
        if op == ">=":
            return L >= R
        if op == "<":
            return L < R
        if op == "<=":
            return L <= R
        Lp, Rp = _shift(L, 1), _shift(R, 1)
        if op == "crosses_above":
            return (L > R) & (Lp <= Rp)
        return (L < R) & (Lp >= Rp)              # crosses_below
    # Comparaciones con NaN (calentamiento) → False: sin dato no hay señal.


def group_mask(g: Optional[dict], b: Bars, inds: dict) -> np.ndarray:
    if not g:
        return np.zeros(len(b), dtype=bool)
    parts = [group_mask(r, b, inds) if "rules" in r else rule_mask(r, b, inds) for r in g["rules"]]
    acc = parts[0].copy()
    for p in parts[1:]:
        acc = (acc & p) if g["logic"] == "and" else (acc | p)
    return acc


@dataclass
class Signals:
    entry_long: np.ndarray
    entry_short: np.ndarray
    exit_long: np.ndarray
    exit_short: np.ndarray
    atr: dict[int, np.ndarray]                   # ATR por longitud (stops/objetivos/trailing)


def build_signals(b: Bars, strat: Strategy) -> Signals:
    inds = compute_indicators(b, strat)
    atrs = {}
    for d in (strat.stop, strat.target, strat.trailing):
        if d["type"] == "atr" and d["length"] not in atrs:
            atrs[d["length"]] = ti.atr(b.h, b.l, b.c, d["length"])
    return Signals(group_mask(strat.entry_long, b, inds), group_mask(strat.entry_short, b, inds),
                   group_mask(strat.exit_long, b, inds), group_mask(strat.exit_short, b, inds), atrs)


# ════════════════════════════════════════════════════════════════════════════
# Simulación
# ════════════════════════════════════════════════════════════════════════════
@dataclass
class Costs:
    spread: float = 0.0
    commission_per_lot: float = 0.0
    slippage: float = 0.0

    @property
    def half(self) -> float:
        return self.spread / 2.0


@dataclass
class Account:
    capital: float
    sizing: dict                                 # {"mode": "risk", "risk_pct"} | {"mode": "fixed", "lots"}
    spec: ContractSpec
    conv: Converter
    costs: Costs


@dataclass
class _Pos:
    side: int
    entry_i: int
    entry_px: float
    lots: float
    units: float
    stop: Optional[float]
    init_stop: Optional[float]
    target: Optional[float]
    risk_unit: Optional[float]
    risk_money: Optional[float]
    equity_in: float
    best: float
    capped: bool
    mfe: float = 0.0
    mae: float = 0.0
    trailed: bool = False
    stops: list = field(default_factory=list)    # [(índice desde el que rige, nivel)]


@dataclass
class SimResult:
    start: int
    end: int
    trades: list[dict]
    equity: np.ndarray                           # MTM al cierre de cada vela de [start, end)
    skipped_min: int = 0                         # omitidas por volumen mínimo
    skipped_nodata: int = 0                      # omitidas sin dato para el stop (ATR en calentamiento)
    capped: int = 0
    broke: bool = False                          # capital agotado


def _dist(d: dict, px: float, i: int, sig: Signals) -> float:
    """Distancia en precio de un stop/objetivo/trailing en la vela de la señal `i`."""
    typ = d["type"]
    if typ == "price":
        return float(d["value"])
    if typ == "pct":
        return px * float(d["value"]) / 100.0
    if typ == "atr":
        a = sig.atr[d["length"]][i] if i >= 0 else np.nan
        return float(d["value"]) * float(a) if np.isfinite(a) else math.nan
    return math.nan


def simulate(b: Bars, sig: Signals, strat: Strategy, acc: Account, start: int, end: int,
             deadline: Optional[float] = None, end_reason: str = "fin de datos") -> SimResult:
    """Simula las velas [start, end). Las señales de la vela start−1 NO se usan
    (cada tramo empieza plano); los indicadores sí pueden usar velas anteriores."""
    spec, conv, costs = acc.spec, acc.conv, acc.costs
    hs, slip, comm = costs.half, costs.slippage, costs.commission_per_lot
    o, h, lo, c = b.o, b.h, b.l, b.c
    allow_long = strat.direction in ("long", "both")
    allow_short = strat.direction in ("short", "both")
    res = SimResult(start, end, [], np.zeros(max(0, end - start)))
    cash = acc.capital
    pos: Optional[_Pos] = None
    pending: Optional[tuple] = None              # ('enter', side) | ('exit', motivo) | ('reverse', side, motivo)

    def close(p: _Pos, i: int, level: float, reason: str, at: str, limit: bool = False) -> None:
        nonlocal cash
        px = level - p.side * (hs + (0.0 if limit else slip))
        pnl = p.units * (px - p.entry_px) * p.side * conv(px) - p.lots * comm
        cash += pnl
        res.trades.append({
            "side": "long" if p.side > 0 else "short",
            "entry_index": p.entry_i, "exit_index": i, "exit_at": at,
            "entry_price": p.entry_px, "exit_price": px,
            "sl": p.init_stop, "tp": p.target, "sl_final": p.stop,
            "lots": p.lots, "units": p.units,
            "pnl": pnl, "pnl_pct": pnl / p.equity_in * 100.0 if p.equity_in > 0 else None,
            "r": pnl / p.risk_money if p.risk_money else None,
            "risk": p.risk_money,
            "commission": p.lots * comm,
            "mfe": p.mfe, "mae": p.mae,
            "mfe_r": p.mfe / p.risk_unit if p.risk_unit else None,
            "mae_r": p.mae / p.risk_unit if p.risk_unit else None,
            "reason": reason, "bars": i - p.entry_i + 1,
            "capped": p.capped, "stops": p.stops,
        })

    def open_pos(side: int, i: int) -> Optional[_Pos]:
        if cash <= 0:
            res.broke = True
            return None
        fill = o[i] + side * (hs + slip)
        stop_cfg = strat.stop if strat.stop["type"] != "none" else strat.trailing
        stop = stop_dist = None
        if stop_cfg["type"] != "none":
            stop_dist = _dist(stop_cfg, fill, i - 1, sig)
            if not (stop_dist > 0):
                res.skipped_nodata += 1
                return None
            stop = fill - side * stop_dist
        target = None
        tcfg = strat.target
        if tcfg["type"] == "r":
            target = fill + side * float(tcfg["value"]) * stop_dist
        elif tcfg["type"] != "none":
            td = _dist(tcfg, fill, i - 1, sig)
            if not (td > 0):
                res.skipped_nodata += 1
                return None
            target = fill + side * td
        risk_unit = (stop_dist + hs + slip) if stop is not None else None
        stop_fill = (stop - side * (hs + slip)) if stop is not None else fill
        if acc.sizing["mode"] == "risk":
            sz = size_by_risk(cash * acc.sizing["risk_pct"] / 100.0, risk_unit, stop_fill, spec, conv, comm)
        else:
            sz = size_fixed(acc.sizing["lots"], spec)
        if sz.below_min:
            res.skipped_min += 1
            return None
        units = sz.lots * spec.contract
        risk_money = None
        if risk_unit is not None:
            risk_money = sz.lots * (risk_unit * spec.contract * conv(stop_fill) + comm)
        if sz.capped:
            res.capped += 1
        p = _Pos(side, i, fill, sz.lots, units, stop, stop, target, risk_unit, risk_money, cash, float(o[i]), sz.capped)
        if stop is not None:
            p.stops.append((i, stop))
        return p

    for i in range(start, end):
        if deadline is not None and (i & 255) == 0 and time.perf_counter() > deadline:
            raise BacktestLimit("tiempo")
        # 1 · Órdenes decididas al cierre anterior → apertura de esta vela.
        if pending is not None:
            kind = pending[0]
            if pos is not None and kind in ("exit", "reverse"):
                pos.mfe = max(pos.mfe, (o[i] - pos.entry_px) * pos.side)
                pos.mae = max(pos.mae, (pos.entry_px - o[i]) * pos.side)
                close(pos, i, o[i], pending[-1], "open")
                pos = None
            if pos is None and kind in ("enter", "reverse"):
                pos = open_pos(pending[1], i)
            pending = None
        # 2 · Stop / objetivo dentro de la vela (apertura primero; misma vela → stop).
        if pos is not None:
            s = pos.side
            adverse, fav = (lo[i], h[i]) if s > 0 else (h[i], lo[i])
            reason_stop = "trailing" if pos.trailed else "stop"
            if pos.stop is not None and (o[i] - pos.stop) * s <= 0:
                pos.mae = max(pos.mae, (pos.entry_px - o[i]) * s)
                close(pos, i, o[i], reason_stop, "open")
                pos = None
            elif pos.target is not None and (o[i] - pos.target) * s >= 0:
                pos.mfe = max(pos.mfe, (o[i] - pos.entry_px) * s)
                close(pos, i, o[i], "objetivo", "open", limit=True)
                pos = None
            elif pos.stop is not None and (adverse - pos.stop) * s <= 0:
                pos.mfe = max(pos.mfe, (o[i] - pos.entry_px) * s)
                pos.mae = max(pos.mae, (pos.entry_px - pos.stop) * s)
                close(pos, i, pos.stop, reason_stop, "intrabar")
                pos = None
            elif pos.target is not None and (fav - pos.target) * s >= 0:
                pos.mfe = max(pos.mfe, (pos.target - pos.entry_px) * s)
                pos.mae = max(pos.mae, (pos.entry_px - adverse) * s)
                close(pos, i, pos.target, "objetivo", "intrabar", limit=True)
                pos = None
            else:
                pos.mfe = max(pos.mfe, (fav - pos.entry_px) * s)
                pos.mae = max(pos.mae, (pos.entry_px - adverse) * s)
        # 3 · Cierre de la vela: trailing, salida por tiempo y señales → orden para t+1.
        if pos is not None and strat.trailing["type"] != "none":
            s = pos.side
            pos.best = max(pos.best, h[i]) if s > 0 else min(pos.best, lo[i])
            td = _dist(strat.trailing, pos.best, i, sig)
            if td > 0:
                new = pos.best - s * td
                if pos.stop is None or (new - pos.stop) * s > 1e-12:
                    pos.stop = new
                    pos.trailed = True
                    pos.stops.append((i + 1, new))
        if i < end - 1:
            el = bool(sig.entry_long[i]) and allow_long
            es = bool(sig.entry_short[i]) and allow_short
            if el and es:
                el = es = False                  # conflicto: no se entra
            if pos is not None:
                timed = strat.max_bars is not None and (i - pos.entry_i + 1) >= strat.max_bars
                if pos.side > 0:
                    if es:
                        pending = ("reverse", -1, "señal contraria")
                    elif sig.exit_long[i]:
                        pending = ("exit", "señal de salida")
                    elif timed:
                        pending = ("exit", "tiempo")
                else:
                    if el:
                        pending = ("reverse", 1, "señal contraria")
                    elif sig.exit_short[i]:
                        pending = ("exit", "señal de salida")
                    elif timed:
                        pending = ("exit", "tiempo")
            elif el:
                pending = ("enter", 1)
            elif es:
                pending = ("enter", -1)
        # 4 · Equity al cierre (valor de liquidación de la posición abierta).
        eq = cash
        if pos is not None:
            px = c[i] - pos.side * (hs + slip)
            eq += pos.units * (px - pos.entry_px) * pos.side * conv(px) - pos.lots * comm
        res.equity[i - start] = eq
    if pos is not None and end > start:
        close(pos, end - 1, c[end - 1], end_reason, "close")
    return res
