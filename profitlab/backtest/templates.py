"""Backtesting · plantillas iniciales (editables en el panel del terminal).

Son estrategias de libro, sin optimizar: sirven de punto de partida y de
ejemplo del formato declarativo. Cada una pasa por `parse_strategy` en las
pruebas, así que siempre son válidas.
"""

from __future__ import annotations

import copy


def _rule(left: dict, op: str, right: dict) -> dict:
    return {"left": left, "op": op, "right": right}


def _all(*rules: dict) -> dict:
    return {"logic": "and", "rules": list(rules)}


TEMPLATES: list[dict] = [
    {
        "key": "ma_cross",
        "name": "Cruce de medias",
        "description": "Compra cuando la EMA 20 cruza al alza la EMA 50 y vende en el cruce contrario "
                       "(la señal opuesta da la vuelta a la posición). Stop a 2 ATR y objetivo a 2 R.",
        "strategy": {
            "name": "Cruce de medias",
            "direction": "both",
            "indicators": [
                {"id": "rapida", "type": "ema", "length": 20, "source": "close"},
                {"id": "lenta", "type": "ema", "length": 50, "source": "close"},
            ],
            "entry_long": _all(_rule({"ind": "rapida"}, "crosses_above", {"ind": "lenta"})),
            "entry_short": _all(_rule({"ind": "rapida"}, "crosses_below", {"ind": "lenta"})),
            "exit_long": None, "exit_short": None,
            "stop": {"type": "atr", "value": 2, "length": 14},
            "target": {"type": "r", "value": 2},
            "trailing": None,
            "max_bars": None,
        },
    },
    {
        "key": "donchian_breakout",
        "name": "Ruptura Donchian",
        "description": "Sistema de tortuga simplificado: entra al cerrar por encima del máximo (o por debajo "
                       "del mínimo) de las 20 velas anteriores y sale al romper el canal de 10 velas en contra. "
                       "Stop inicial a 2 ATR.",
        "strategy": {
            "name": "Ruptura Donchian",
            "direction": "both",
            "indicators": [
                {"id": "canal", "type": "donchian", "length": 20},
                {"id": "salida", "type": "donchian", "length": 10},
            ],
            "entry_long": _all(_rule({"price": "close"}, ">", {"ind": "canal", "line": "upper", "offset": 1})),
            "entry_short": _all(_rule({"price": "close"}, "<", {"ind": "canal", "line": "lower", "offset": 1})),
            "exit_long": _all(_rule({"price": "close"}, "<", {"ind": "salida", "line": "lower", "offset": 1})),
            "exit_short": _all(_rule({"price": "close"}, ">", {"ind": "salida", "line": "upper", "offset": 1})),
            "stop": {"type": "atr", "value": 2, "length": 14},
            "target": {"type": "none"},
            "trailing": None,
            "max_bars": None,
        },
    },
    {
        "key": "rsi_reversion",
        "name": "RSI reversión",
        "description": "Compra cuando el RSI 14 sale de sobreventa (cruza al alza 30) y vende cuando sale de "
                       "sobrecompra (cruza a la baja 70). Sale al volver a 50, a los 30 velas o con el stop "
                       "a 1,5 ATR.",
        "strategy": {
            "name": "RSI reversión",
            "direction": "both",
            "indicators": [{"id": "rsi", "type": "rsi", "length": 14, "source": "close"}],
            "entry_long": _all(_rule({"ind": "rsi"}, "crosses_above", {"value": 30})),
            "entry_short": _all(_rule({"ind": "rsi"}, "crosses_below", {"value": 70})),
            "exit_long": _all(_rule({"ind": "rsi"}, ">=", {"value": 50})),
            "exit_short": _all(_rule({"ind": "rsi"}, "<=", {"value": 50})),
            "stop": {"type": "atr", "value": 1.5, "length": 14},
            "target": {"type": "none"},
            "trailing": None,
            "max_bars": 30,
        },
    },
]


def templates() -> list[dict]:
    return copy.deepcopy(TEMPLATES)
