"""Backtesting · especificación del instrumento y tamaño de posición por riesgo.

Réplica en Python del motor de lotaje del Aula (api/lib/lotsize.php del repo
del front), con la misma física y las mismas reglas:

    P/L (moneda cotizada) = lotes × tamaño_de_contrato × Δprecio
    conversión a la cuenta (USD):
      · cotizada = cuenta (EURUSD, XAUUSD…)      → ×1
      · base = cuenta (USDJPY, USDCAD…)          → ÷ precio de salida
      · resto (EURGBP, GER40 en EUR…)            → × «1 cotizada = r USD», que
        el usuario debe indicar (constante en todo el backtest): nunca se inventa.
    lotes = riesgo / (distancia_de_riesgo × contrato × conversión + comisión por lote)

El volumen se ajusta HACIA ABAJO al step (nunca se sube el riesgo); si queda
por debajo del mínimo la operación NO se toma (se cuenta como omitida).

Contratos: solo hay valor por defecto donde existe un estándar de mercado:
Forex 100 000 unidades por lote, oro (XAUUSD) 100 oz, plata (XAGUSD) 5 000 oz y
acciones/ETF 1 acción por unidad (volumen mínimo y step 1). Índices, cripto,
materias primas, futuros, bonos y el resto de metales dependen del broker →
el usuario debe indicar contrato, volumen mínimo y step; si faltan, no se calcula.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

LOT_EPS = 1e-9
ACCOUNT_CCY = "USD"

# Moneda de cotización de los índices fuera de EE. UU. (por su bolsa).
_INDEX_QUOTE = {"GER40": "EUR", "FRA40": "EUR", "EU50": "EUR", "ESP35": "EUR", "UK100": "GBP",
                "JP225": "JPY", "HK50": "HKD", "AUS200": "AUD"}

# Contratos estándar (unidades por lote) fuera del forex.
_STANDARD = {"XAUUSD": 100.0, "XAGUSD": 5000.0}


@dataclass(frozen=True)
class ContractSpec:
    symbol: str
    contract: Optional[float]        # unidades por lote (None = depende del broker)
    vol_min: Optional[float]
    vol_step: Optional[float]
    vol_max: Optional[float]
    base: Optional[str]
    quote: str
    decimals: int
    standard: bool                   # True si el contrato es un estándar de mercado

    @property
    def tick(self) -> float:
        return 10.0 ** (-self.decimals)

    def public(self) -> dict:
        return {"contract": self.contract, "vol_min": self.vol_min, "vol_step": self.vol_step,
                "vol_max": self.vol_max, "quote": self.quote, "account_currency": ACCOUNT_CCY,
                "decimals": self.decimals, "standard": self.standard}


def default_spec(symbol: str, cls: str, decimals: int) -> ContractSpec:
    """Especificación por defecto a partir del catálogo del terminal (símbolo y clase)."""
    s = symbol.upper()
    if cls == "forex" and len(s) == 6:
        return ContractSpec(s, 100000.0, 0.01, 0.01, 100.0, s[:3], s[3:], decimals, True)
    if s in _STANDARD:
        return ContractSpec(s, _STANDARD[s], 0.01, 0.01, 100.0, s[:3], "USD", decimals, True)
    if cls in ("acciones", "etf"):
        return ContractSpec(s, 1.0, 1.0, 1.0, None, None, "USD", decimals, True)
    quote = _INDEX_QUOTE.get(s, "USD") if cls == "indices" else "USD"
    return ContractSpec(s, None, None, None, None, None, quote, decimals, False)


def with_overrides(spec: ContractSpec, contract=None, vol_min=None, vol_step=None, vol_max=None) -> ContractSpec:
    """La especificación del usuario (su broker) manda sobre la del catálogo."""
    return ContractSpec(spec.symbol,
                        spec.contract if contract is None else float(contract),
                        spec.vol_min if vol_min is None else float(vol_min),
                        spec.vol_step if vol_step is None else float(vol_step),
                        spec.vol_max if vol_max is None else float(vol_max),
                        spec.base, spec.quote, spec.decimals, spec.standard and contract is None)


def conversion_mode(spec: ContractSpec) -> str:
    if spec.quote == ACCOUNT_CCY:
        return "same"
    if spec.base == ACCOUNT_CCY:
        return "inverse"
    return "rate"


class Converter:
    """Moneda cotizada → cuenta (USD) al precio de salida `px`."""

    def __init__(self, mode: str, rate: Optional[float] = None):
        if mode == "rate" and not (rate and rate > 0):
            raise ValueError("Falta el tipo de cambio de la moneda cotizada a USD.")
        self.mode, self.rate = mode, rate

    def __call__(self, px: float) -> float:
        if self.mode == "same":
            return 1.0
        if self.mode == "inverse":
            return 1.0 / px
        return float(self.rate)


def step_decimals(step: float) -> int:
    """Decimales de un step (0.01 → 2, 0.1 → 1, 1 → 0)."""
    d = 0
    while d < 8 and abs(round(step * 10 ** d) - step * 10 ** d) > LOT_EPS:
        d += 1
    return d


def floor_step(raw: float, step: float) -> float:
    """Ajusta HACIA ABAJO al múltiplo del step sin errores de coma flotante (0.19999999 → 0.20)."""
    n = math.floor(round(raw / step, 6) + LOT_EPS)
    return round(n * step, step_decimals(step))


@dataclass(frozen=True)
class Size:
    lots: float
    below_min: bool
    capped: bool
    loss_per_lot: float              # pérdida por lote si salta el stop (cuenta), comisión incluida


def size_by_risk(risk_money: float, risk_per_unit: float, stop_fill: float, spec: ContractSpec,
                 conv: Converter, commission_per_lot: float) -> Size:
    """lotes = riesgo / (distancia_de_riesgo × contrato × conversión(stop) + comisión).

    `risk_per_unit`: pérdida en precio por unidad si salta el stop, costes de
    salida incluidos (distancia + medio spread + deslizamiento). La conversión
    se hace al precio donde se cerraría la pérdida (exacto también en USDJPY)."""
    loss_per_lot = risk_per_unit * spec.contract * conv(stop_fill) + commission_per_lot
    if not (loss_per_lot > 0) or not math.isfinite(loss_per_lot):
        return Size(0.0, True, False, loss_per_lot)
    lots = floor_step(risk_money / loss_per_lot, spec.vol_step)
    if lots + LOT_EPS < spec.vol_min:
        return Size(0.0, True, False, loss_per_lot)
    capped = False
    if spec.vol_max and lots > spec.vol_max:
        lots, capped = floor_step(spec.vol_max, spec.vol_step), True
    return Size(lots, False, capped, loss_per_lot)


def size_fixed(lots: float, spec: ContractSpec) -> Size:
    v = floor_step(lots, spec.vol_step)
    if v + LOT_EPS < spec.vol_min:
        return Size(0.0, True, False, 0.0)
    capped = False
    if spec.vol_max and v > spec.vol_max:
        v, capped = floor_step(spec.vol_max, spec.vol_step), True
    return Size(v, False, capped, 0.0)
