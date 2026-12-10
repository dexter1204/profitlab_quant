"""Backtesting · validación ESTRICTA de la petición y de la estrategia declarativa.

La estrategia es JSON: no se ejecuta código del usuario. Solo se admiten los
indicadores, operandos y operadores de estas tablas, con límites numéricos;
cualquier clave desconocida es un error (422 con un mensaje en español que
nombra el campo).

Estrategia
----------
{
  "name": "Cruce de medias",
  "direction": "long" | "short" | "both",
  "indicators": [ {"id": "rapida", "type": "ema", "length": 20, "source": "close"}, … ],
  "entry_long":  {"logic": "and" | "or", "rules": [ regla | grupo, … ]},
  "entry_short": grupo | null,
  "exit_long":   grupo | null,          (salida por señal, a la apertura siguiente)
  "exit_short":  grupo | null,
  "stop":     {"type": "none" | "price" | "pct" | "atr", "value": 2, "length": 14},
  "target":   {"type": "none" | "price" | "pct" | "atr" | "r", "value": 2, "length": 14},
  "trailing": {"type": "none" | "price" | "pct" | "atr", "value": 3, "length": 14} | null,
  "max_bars": 20 | null                  (salida por tiempo)
}
regla   = {"left": operando, "op": ">" | ">=" | "<" | "<=" | "crosses_above" | "crosses_below", "right": operando}
operando = {"ind": "rapida", "line": "upper", "offset": 0} | {"price": "close", "offset": 1} | {"value": 30}

  · "price" en stop/target/trailing es una DISTANCIA en precio (p. ej. 5.0 en el
    oro = 5 USD por onza), no un nivel absoluto; "pct" es % del precio de
    entrada; "atr" son múltiplos del ATR(length) de la vela de la señal; "r" son
    múltiplos de la distancia del stop.
  · offset = velas hacia ATRÁS (0 = la vela de la señal). Nunca hacia delante.
"""

from __future__ import annotations

import calendar
import math
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Optional

SOURCES = ("close", "open", "high", "low", "hl2", "hlc3", "ohlc4")
OPS = (">", ">=", "<", "<=", "crosses_above", "crosses_below")
DIRECTIONS = ("long", "short", "both")
ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
SYMBOL_RE = re.compile(r"^[A-Z0-9.^=_-]{1,16}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MAX_INDICATORS = 10
MAX_RULES = 16                  # reglas por bloque (entrada/salida de cada lado)
MAX_DEPTH = 3                   # anidamiento de grupos
MAX_OFFSET = 50
MAX_FOLDS = 10
MAX_NAME = 60

# Tipo → (parámetros: nombre → (tipo, mín, máx, defecto)), líneas (la primera es la de defecto)
INDICATOR_TYPES: dict[str, tuple[dict[str, tuple], tuple[str, ...]]] = {
    "sma": ({"length": ("int", 1, 500, 20), "source": ("src", None, None, "close")}, ("value",)),
    "ema": ({"length": ("int", 1, 500, 20), "source": ("src", None, None, "close")}, ("value",)),
    "rsi": ({"length": ("int", 2, 200, 14), "source": ("src", None, None, "close")}, ("value",)),
    "atr": ({"length": ("int", 1, 200, 14)}, ("value",)),
    "macd": ({"fast": ("int", 1, 200, 12), "slow": ("int", 2, 400, 26), "signal": ("int", 1, 200, 9),
              "source": ("src", None, None, "close")}, ("macd", "signal", "hist")),
    "bollinger": ({"length": ("int", 2, 500, 20), "mult": ("float", 0.1, 10.0, 2.0),
                   "source": ("src", None, None, "close")}, ("middle", "upper", "lower")),
    "donchian": ({"length": ("int", 1, 500, 20)}, ("middle", "upper", "lower")),
    "vwap": ({"source": ("src", None, None, "hlc3")}, ("value",)),
}

DIST_TYPES = ("none", "price", "pct", "atr")
TARGET_TYPES = DIST_TYPES + ("r",)


class SpecError(ValueError):
    """Entrada no válida (→ 422). El mensaje nombra el campo y es apto para el cliente."""


# ── utilidades de validación ────────────────────────────────────────────────
def _obj(v: Any, path: str, allowed: tuple[str, ...]) -> dict:
    if not isinstance(v, dict):
        raise SpecError(f"{path}: se esperaba un objeto.")
    extra = [k for k in v if k not in allowed]
    if extra:
        raise SpecError(f"{path}: campo no admitido «{str(extra[0])[:24]}».")
    return v


def _num(v: Any, path: str, lo: float, hi: float, integer: bool = False, default=None, allow_none: bool = False):
    if v is None:
        if default is not None:
            return default
        if allow_none:
            return None
        raise SpecError(f"{path}: falta el valor.")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise SpecError(f"{path}: debe ser un número.")
    f = float(v)
    if not math.isfinite(f):
        raise SpecError(f"{path}: debe ser un número finito.")
    if integer and f != int(f):
        raise SpecError(f"{path}: debe ser un número entero.")
    if f < lo or f > hi:
        raise SpecError(f"{path}: debe estar entre {lo:g} y {hi:g}.")
    return int(f) if integer else f


def _choice(v: Any, path: str, options: tuple[str, ...], default: Optional[str] = None) -> str:
    if v is None and default is not None:
        return default
    if not isinstance(v, str) or v not in options:
        raise SpecError(f"{path}: usa uno de: {', '.join(options)}.")
    return v


def parse_date(v: Any, path: str) -> Optional[int]:
    """'AAAA-MM-DD' → segundos de la hora de pared (00:00 de ese día), como las velas."""
    if v is None or v == "":
        return None
    if not isinstance(v, str) or not DATE_RE.match(v):
        raise SpecError(f"{path}: usa el formato AAAA-MM-DD.")
    try:
        d = date.fromisoformat(v)
    except ValueError:
        raise SpecError(f"{path}: fecha no válida.") from None
    if d.year < 1971 or d.year > 2100:
        raise SpecError(f"{path}: fecha fuera de rango.")
    return calendar.timegm(d.timetuple())


# ── estrategia ──────────────────────────────────────────────────────────────
@dataclass
class Strategy:
    name: str
    direction: str
    indicators: list[dict]                       # {"id", "type", **params}
    entry_long: Optional[dict]
    entry_short: Optional[dict]
    exit_long: Optional[dict]
    exit_short: Optional[dict]
    stop: dict                                   # {"type", "value"?, "length"?}
    target: dict
    trailing: dict
    max_bars: Optional[int]
    n_params: int = 0                            # parámetros libres (aviso de sobreoptimización)

    def public(self) -> dict:
        return {k: getattr(self, k) for k in ("name", "direction", "indicators", "entry_long", "entry_short",
                                              "exit_long", "exit_short", "stop", "target", "trailing", "max_bars")}


def _indicator(v: Any, path: str) -> dict:
    if not isinstance(v, dict):
        raise SpecError(f"{path}: se esperaba un objeto.")
    typ = _choice(v.get("type"), f"{path}.type", tuple(INDICATOR_TYPES))
    params, _lines = INDICATOR_TYPES[typ]
    _obj(v, path, ("id", "type") + tuple(params))
    iid = v.get("id")
    if not isinstance(iid, str) or not ID_RE.match(iid):
        raise SpecError(f"{path}.id: usa minúsculas, números o «_» (máx. 16, empezando por letra).")
    out = {"id": iid, "type": typ}
    for k, (kind, lo, hi, dflt) in params.items():
        if kind == "src":
            out[k] = _choice(v.get(k), f"{path}.{k}", SOURCES, dflt)
        else:
            out[k] = _num(v.get(k), f"{path}.{k}", lo, hi, integer=(kind == "int"), default=dflt)
    if typ == "macd" and out["fast"] >= out["slow"]:
        raise SpecError(f"{path}: la media rápida del MACD debe ser menor que la lenta.")
    return out


def _operand(v: Any, path: str, inds: dict[str, dict], counter: list[int]) -> dict:
    if not isinstance(v, dict):
        raise SpecError(f"{path}: se esperaba un operando.")
    if "ind" in v:
        _obj(v, path, ("ind", "line", "offset"))
        iid = v.get("ind")
        if iid not in inds:
            raise SpecError(f"{path}.ind: indicador «{str(iid)[:16]}» no definido.")
        lines = INDICATOR_TYPES[inds[iid]["type"]][1]
        line = _choice(v.get("line"), f"{path}.line", lines, lines[0])
        off = _num(v.get("offset"), f"{path}.offset", 0, MAX_OFFSET, integer=True, default=0)
        return {"ind": iid, "line": line, "offset": off}
    if "price" in v:
        _obj(v, path, ("price", "offset"))
        return {"price": _choice(v.get("price"), f"{path}.price", SOURCES),
                "offset": _num(v.get("offset"), f"{path}.offset", 0, MAX_OFFSET, integer=True, default=0)}
    if "value" in v:
        _obj(v, path, ("value",))
        counter[0] += 1                           # umbral = parámetro libre
        return {"value": _num(v.get("value"), f"{path}.value", -1e9, 1e9)}
    raise SpecError(f"{path}: indica «ind», «price» o «value».")


def _group(v: Any, path: str, inds: dict[str, dict], counter: list[int], depth: int = 1, budget: Optional[list[int]] = None) -> dict:
    budget = budget if budget is not None else [0]
    _obj(v, path, ("logic", "rules"))
    logic = _choice(v.get("logic"), f"{path}.logic", ("and", "or"), "and")
    rules = v.get("rules")
    if not isinstance(rules, list) or not rules:
        raise SpecError(f"{path}.rules: añade al menos una condición.")
    out = []
    for k, r in enumerate(rules):
        p = f"{path}.rules[{k}]"
        if isinstance(r, dict) and "rules" in r:
            if depth >= MAX_DEPTH:
                raise SpecError(f"{p}: como mucho {MAX_DEPTH} niveles de grupos.")
            out.append(_group(r, p, inds, counter, depth + 1, budget))
            continue
        budget[0] += 1
        if budget[0] > MAX_RULES:
            raise SpecError(f"{path}: como mucho {MAX_RULES} condiciones por bloque.")
        _obj(r, p, ("left", "op", "right"))
        left = _operand(r.get("left"), f"{p}.left", inds, counter)
        op = _choice(r.get("op"), f"{p}.op", OPS)
        right = _operand(r.get("right"), f"{p}.right", inds, counter)
        if "value" in left and "value" in right:
            raise SpecError(f"{p}: compara al menos un indicador o un precio.")
        out.append({"left": left, "op": op, "right": right})
    return {"logic": logic, "rules": out}


def _dist(v: Any, path: str, types: tuple[str, ...], counter: list[int], optional: bool = True) -> dict:
    if v is None:
        return {"type": "none"}
    _obj(v, path, ("type", "value", "length"))
    typ = _choice(v.get("type"), f"{path}.type", types)
    if typ == "none":
        return {"type": "none"}
    hi = {"price": 1e9, "pct": 50.0, "atr": 50.0, "r": 50.0}[typ]
    out = {"type": typ, "value": _num(v.get("value"), f"{path}.value", 1e-9, hi)}
    counter[0] += 1
    if typ == "atr":
        out["length"] = _num(v.get("length"), f"{path}.length", 1, 200, integer=True, default=14)
        counter[0] += 1
    return out


def parse_strategy(raw: Any) -> Strategy:
    v = _obj(raw, "strategy", ("name", "direction", "indicators", "entry_long", "entry_short", "exit_long",
                               "exit_short", "stop", "target", "trailing", "max_bars"))
    name = v.get("name") or "Estrategia"
    if not isinstance(name, str):
        raise SpecError("strategy.name: debe ser texto.")
    name = re.sub(r"[\x00-\x1f<>]", "", name).strip()[:MAX_NAME] or "Estrategia"
    direction = _choice(v.get("direction"), "strategy.direction", DIRECTIONS)
    raw_inds = v.get("indicators") or []
    if not isinstance(raw_inds, list):
        raise SpecError("strategy.indicators: se esperaba una lista.")
    if len(raw_inds) > MAX_INDICATORS:
        raise SpecError(f"strategy.indicators: como mucho {MAX_INDICATORS} indicadores.")
    counter = [0]
    inds: dict[str, dict] = {}
    for k, ri in enumerate(raw_inds):
        ind = _indicator(ri, f"strategy.indicators[{k}]")
        if ind["id"] in inds:
            raise SpecError(f"strategy.indicators[{k}].id: «{ind['id']}» está repetido.")
        inds[ind["id"]] = ind
        counter[0] += sum(1 for p, d in INDICATOR_TYPES[ind["type"]][0].items() if d[0] in ("int", "float"))

    def block(key: str, required: bool) -> Optional[dict]:
        b = v.get(key)
        if b is None or (isinstance(b, dict) and not b.get("rules") and not required):
            if required:
                raise SpecError(f"strategy.{key}: añade al menos una condición de entrada.")
            return None
        return _group(b, f"strategy.{key}", inds, counter)

    entry_long = block("entry_long", direction in ("long", "both"))
    entry_short = block("entry_short", direction in ("short", "both"))
    exit_long = block("exit_long", False)
    exit_short = block("exit_short", False)
    if direction == "long":
        entry_short = exit_short = None
    elif direction == "short":
        entry_long = exit_long = None
    stop = _dist(v.get("stop"), "strategy.stop", DIST_TYPES, counter)
    target = _dist(v.get("target"), "strategy.target", TARGET_TYPES, counter)
    trailing = _dist(v.get("trailing"), "strategy.trailing", DIST_TYPES, counter)
    max_bars = _num(v.get("max_bars"), "strategy.max_bars", 1, 5000, integer=True, allow_none=True)
    if max_bars is not None:
        counter[0] += 1
    if target["type"] == "r" and stop["type"] == "none" and trailing["type"] == "none":
        raise SpecError("strategy.target: un objetivo en R necesita un stop (o un trailing).")
    used = _used_ids(entry_long, entry_short, exit_long, exit_short)
    return Strategy(name, direction, list(inds.values()), entry_long, entry_short, exit_long, exit_short,
                    stop, target, trailing, max_bars, n_params=counter[0] - _unused_params(inds, used))


def _used_ids(*groups) -> set[str]:
    out: set[str] = set()

    def walk(g):
        if not g:
            return
        for r in g["rules"]:
            if "rules" in r:
                walk(r)
            else:
                for side in ("left", "right"):
                    if "ind" in r[side]:
                        out.add(r[side]["ind"])
    for g in groups:
        walk(g)
    return out


def _unused_params(inds: dict[str, dict], used: set[str]) -> int:
    return sum(sum(1 for d in INDICATOR_TYPES[i["type"]][0].values() if d[0] in ("int", "float"))
               for iid, i in inds.items() if iid not in used)


# ── petición completa ───────────────────────────────────────────────────────
@dataclass
class RunRequest:
    symbol: str
    tf: str
    date_from: Optional[int]
    date_to: Optional[int]
    capital: float
    sizing: dict                     # {"mode": "risk", "risk_pct"} | {"mode": "fixed", "lots"}
    spread: float
    commission_per_lot: float
    slippage: float
    contract: dict                   # overrides: contract, vol_min, vol_step, vol_max (o None)
    quote_to_account: Optional[float]
    oos: Optional[dict]              # {"mode": "pct", "value"} | {"mode": "date", "value": ts}
    walk_forward: Optional[int]      # nº de tramos
    strategy: Strategy
    extras: dict = field(default_factory=dict)


REQUEST_KEYS = ("symbol", "tf", "from", "to", "capital", "sizing", "costs", "contract", "quote_to_account",
                "oos", "walk_forward", "strategy")


def parse_request(raw: Any, timeframes: tuple[str, ...]) -> RunRequest:
    v = _obj(raw, "petición", REQUEST_KEYS)
    sym = v.get("symbol")
    if not isinstance(sym, str) or not SYMBOL_RE.match(sym.upper().strip()):
        raise SpecError("symbol: símbolo no válido.")
    tf = _choice(v.get("tf"), "tf", timeframes)
    d_from = parse_date(v.get("from"), "from")
    d_to = parse_date(v.get("to"), "to")
    if d_from is not None and d_to is not None and d_to <= d_from:
        raise SpecError("to: la fecha final debe ser posterior a la inicial.")
    capital = _num(v.get("capital"), "capital", 100, 1e9, default=10000.0)

    sz = _obj(v.get("sizing") or {"mode": "risk", "risk_pct": 1.0}, "sizing", ("mode", "risk_pct", "lots"))
    mode = _choice(sz.get("mode"), "sizing.mode", ("risk", "fixed"), "risk")
    if mode == "risk":
        sizing = {"mode": "risk", "risk_pct": _num(sz.get("risk_pct"), "sizing.risk_pct", 0.01, 10.0, default=1.0)}
    else:
        sizing = {"mode": "fixed", "lots": _num(sz.get("lots"), "sizing.lots", 1e-6, 1e6)}

    costs = _obj(v.get("costs") or {}, "costs", ("spread", "commission_per_lot", "slippage"))
    spread = _num(costs.get("spread"), "costs.spread", 0, 1e6, default=0.0)
    commission = _num(costs.get("commission_per_lot"), "costs.commission_per_lot", 0, 1e5, default=0.0)
    slippage = _num(costs.get("slippage"), "costs.slippage", 0, 1e6, default=0.0)

    ct = _obj(v.get("contract") or {}, "contract", ("contract", "vol_min", "vol_step", "vol_max"))
    contract = {
        "contract": _num(ct.get("contract"), "contract.contract", 1e-9, 1e9, allow_none=True),
        "vol_min": _num(ct.get("vol_min"), "contract.vol_min", 1e-9, 1e9, allow_none=True),
        "vol_step": _num(ct.get("vol_step"), "contract.vol_step", 1e-9, 1e9, allow_none=True),
        "vol_max": _num(ct.get("vol_max"), "contract.vol_max", 1e-9, 1e12, allow_none=True),
    }
    if contract["vol_max"] is not None and contract["vol_min"] is not None and contract["vol_max"] < contract["vol_min"]:
        raise SpecError("contract.vol_max: el máximo no puede ser menor que el mínimo.")
    q2a = _num(v.get("quote_to_account"), "quote_to_account", 1e-9, 1e9, allow_none=True)

    oos = None
    if v.get("oos") is not None:
        o = _obj(v.get("oos"), "oos", ("mode", "value"))
        om = _choice(o.get("mode"), "oos.mode", ("pct", "date"))
        if om == "pct":
            oos = {"mode": "pct", "value": _num(o.get("value"), "oos.value", 10, 90)}
        else:
            ts = parse_date(o.get("value"), "oos.value")
            if ts is None:
                raise SpecError("oos.value: indica la fecha de inicio del tramo fuera de muestra.")
            oos = {"mode": "date", "value": ts}
    wf = None
    if v.get("walk_forward") is not None:
        w = _obj(v.get("walk_forward"), "walk_forward", ("folds",))
        wf = _num(w.get("folds"), "walk_forward.folds", 2, MAX_FOLDS, integer=True)

    strategy = parse_strategy(v.get("strategy"))
    if sizing["mode"] == "risk" and strategy.stop["type"] == "none" and strategy.trailing["type"] == "none":
        raise SpecError("sizing: el tamaño por riesgo necesita un stop (o un trailing). Usa lotes fijos o añade un stop.")
    return RunRequest(sym.upper().strip(), tf, d_from, d_to, capital, sizing, spread, commission, slippage,
                      contract, q2a, oos, wf, strategy)
