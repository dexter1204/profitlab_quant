"""Volume Profile (volumen por precio) a partir de barras OHLCV intradía.

Construcción (documentada en METODOLOGIA.md §Volume Profile):

  · Rejilla: `bins` niveles iguales entre el mínimo y el máximo del rango, o
    filas de `row_size` (en unidades de precio) ancladas a múltiplos de ese
    tamaño.
  · Reparto del volumen de cada vela (`method`):
      - "range" (por defecto): proporcional al SOLAPE del rango [low, high] con
        cada fila. Una vela que solo roza una fila le aporta poco (antes le
        aportaba lo mismo que a las filas que cubría enteras).
      - "close": todo el volumen al precio de cierre.
      - "hlc3":  todo el volumen al precio típico (H+L+C)/3.
    Las velas sin rango (high == low) ponen todo su volumen en su fila.
  · POC: fila con más volumen. Empate → la más cercana al centro del rango.
  · Value Area: desde el POC se añade la fila vecina (arriba o abajo) con más
    volumen hasta acumular `value_area` del total (70 % por convención).
    Empate → arriba. VAH/VAL son los bordes superior e inferior de esas filas.

Es una ESTIMACIÓN: el proveedor no entrega el volumen negociado en cada precio
(tick a tick); se reparte el volumen de cada vela dentro de su rango.

numpy puro, sin pandas ni DOM, para poder probarlo de forma aislada.
"""
from __future__ import annotations

import math

import numpy as np

METHODS = ("range", "close", "hlc3")
MAX_ROWS = 400


def _arr(x) -> np.ndarray:
    return np.asarray(x, dtype=float)


def grid(low, high, close, bins: int = 48, row_size: float | None = None) -> np.ndarray:
    """Bordes de la rejilla de precios (len = filas + 1)."""
    low, high, close = _arr(low), _arr(high), _arr(close)
    lo = float(np.nanmin(np.where(np.isfinite(low), low, close)))
    hi = float(np.nanmax(np.where(np.isfinite(high), high, close)))
    if not (math.isfinite(lo) and math.isfinite(hi)):
        raise ValueError("sin precios válidos")
    if row_size and row_size > 0:
        start = math.floor(lo / row_size) * row_size
        n = max(1, int(math.ceil((hi - start) / row_size - 1e-9)))
        if hi >= start + n * row_size:      # el máximo exacto cae en el borde superior
            n += 1
        if n > MAX_ROWS:
            raise ValueError(f"row_size demasiado pequeño: {n} filas (máximo {MAX_ROWS})")
        return start + row_size * np.arange(n + 1)
    if hi <= lo:                            # rango plano: una franja mínima para no dividir por cero
        hi = lo + max(abs(lo) * 1e-6, 1e-9)
    return np.linspace(lo, hi, max(1, int(bins)) + 1)


def allocate(high, low, close, volume, edges, method: str = "range") -> np.ndarray:
    """Matriz (n_velas × n_filas) con el volumen de cada vela repartido en la
    rejilla `edges`. Cada fila de la matriz suma el volumen de su vela."""
    if method not in METHODS:
        raise ValueError(f"método de reparto desconocido: {method!r}")
    high, low, close, volume = _arr(high), _arr(low), _arr(close), _arr(volume)
    edges = _arr(edges)
    rows = len(edges) - 1
    out = np.zeros((len(close), rows), dtype=float)
    last = rows - 1

    def _row(p: float) -> int:
        return int(np.clip(np.searchsorted(edges, p, side="right") - 1, 0, last))

    for i in range(len(close)):
        v = volume[i]
        if not math.isfinite(v) or v <= 0:
            continue
        c = close[i]
        h = high[i] if math.isfinite(high[i]) else c
        l_ = low[i] if math.isfinite(low[i]) else c
        if not (math.isfinite(h) and math.isfinite(l_)):
            continue
        if h < l_:
            h, l_ = l_, h
        if method == "close" and math.isfinite(c):
            out[i, _row(c)] = v
            continue
        if method == "hlc3":
            p = (h + l_ + (c if math.isfinite(c) else (h + l_) / 2)) / 3.0
            out[i, _row(p)] = v
            continue
        if h - l_ <= 0:
            out[i, _row(l_)] = v
            continue
        j0, j1 = _row(l_), _row(h)
        e_lo = edges[j0:j1 + 1]
        e_hi = edges[j0 + 1:j1 + 2]
        overlap = np.clip(np.minimum(h, e_hi) - np.maximum(l_, e_lo), 0.0, None)
        tot = overlap.sum()
        if tot <= 0:
            out[i, j0] = v
        else:
            out[i, j0:j1 + 1] = v * overlap / tot
    return out


def poc_index(vol_bins, edges) -> int:
    """Fila del POC; empate → la más cercana al centro del rango."""
    v = _arr(vol_bins)
    if v.sum() <= 0:
        return 0
    mx = v.max()
    cand = np.flatnonzero(v >= mx * (1 - 1e-12))
    if len(cand) == 1:
        return int(cand[0])
    centers = 0.5 * (edges[:-1] + edges[1:])
    mid = 0.5 * (edges[0] + edges[-1])
    return int(cand[np.argmin(np.abs(centers[cand] - mid))])


def value_area(vol_bins, poc_idx: int, fraction: float = 0.70) -> tuple[int, int]:
    """Índices [lo, hi] (inclusive) del área de valor alrededor del POC."""
    v = _arr(vol_bins)
    n = len(v)
    lo = hi = int(poc_idx)
    acc = float(v[poc_idx]) if n else 0.0
    target = fraction * float(v.sum())
    while acc < target and (lo > 0 or hi < n - 1):
        below = float(v[lo - 1]) if lo > 0 else -1.0
        above = float(v[hi + 1]) if hi < n - 1 else -1.0
        if above >= below:
            hi += 1
            acc += float(v[hi])
        else:
            lo -= 1
            acc += float(v[lo])
    return lo, hi


def _levels(vol_bins, edges, fraction: float) -> dict:
    centers = 0.5 * (edges[:-1] + edges[1:])
    p = poc_index(vol_bins, edges)
    lo, hi = value_area(vol_bins, p, fraction)
    return {"poc": float(centers[p]), "vah": float(edges[hi + 1]), "val": float(edges[lo])}


def compute(high, low, close, volume, bins: int = 48, value_area: float = 0.70,
            method: str = "range", row_size: float | None = None, edges=None) -> dict:
    """Perfil de volumen de un conjunto de velas.

    Retorna dict con: price (centros de fila), volume (por fila), poc, vah,
    val, value_area, total_volume, low, high, bins, bin_width, method.
    """
    close = _arr(close)
    if len(close) == 0:
        raise ValueError("sin barras")
    if edges is None:
        edges = grid(low, high, close, bins=bins, row_size=row_size)
    edges = _arr(edges)
    vol_bins = allocate(high, low, close, volume, edges, method).sum(axis=0)
    total = float(vol_bins.sum())
    centers = 0.5 * (edges[:-1] + edges[1:])
    out = {
        "bins": int(len(centers)),
        "bin_width": float(edges[1] - edges[0]),
        "method": method,
        "price": [float(c) for c in centers],
        "volume": [float(v) for v in vol_bins],
        "value_area": float(value_area),
        "total_volume": total,
        "low": float(edges[0]),
        "high": float(edges[-1]),
    }
    out.update(_levels(vol_bins, edges, value_area))
    return out


def developing(high, low, close, volume, edges, value_area: float = 0.70,
               method: str = "range", groups=None) -> dict:
    """POC / VAH / VAL "en desarrollo": tras cada vela, los niveles del perfil
    ACUMULADO hasta esa vela (sin mirar el volumen futuro). Con `groups`
    (p. ej. la fecha de cada vela) el acumulado se reinicia en cada grupo.
    La rejilla es la del rango completo, para que los niveles sean comparables."""
    edges = _arr(edges)
    per_bar = allocate(high, low, close, volume, edges, method)
    n = per_bar.shape[0]
    poc, vah, val = [None] * n, [None] * n, [None] * n
    acc = np.zeros(per_bar.shape[1])
    prev = None
    for i in range(n):
        g = None if groups is None else groups[i]
        if g != prev:
            acc = np.zeros(per_bar.shape[1])
            prev = g
        acc += per_bar[i]
        if acc.sum() <= 0:
            continue
        lv = _levels(acc, edges, value_area)
        poc[i], vah[i], val[i] = lv["poc"], lv["vah"], lv["val"]
    return {"poc": poc, "vah": vah, "val": val}


def by_group(high, low, close, volume, groups, edges, value_area: float = 0.70,
             method: str = "range") -> list[dict]:
    """Un perfil por grupo (sesión) sobre la MISMA rejilla: POC/VAH/VAL de
    cada día para compararlos entre sí y con el compuesto."""
    edges = _arr(edges)
    per_bar = allocate(high, low, close, volume, edges, method)
    g = np.asarray(groups)
    out = []
    for key in list(dict.fromkeys(g.tolist())):
        idx = np.flatnonzero(g == key)
        vb = per_bar[idx].sum(axis=0)
        if vb.sum() <= 0:
            continue
        item = {"key": key, "first": int(idx[0]), "last": int(idx[-1]),
                "total_volume": float(vb.sum()), "volume": [float(v) for v in vb]}
        item.update(_levels(vb, edges, value_area))
        out.append(item)
    return out


def nodes(price, volume, hvn_ratio: float = 1.25, lvn_ratio: float = 0.5) -> dict:
    """Nodos de volumen del perfil.

    Se suaviza el perfil con una media móvil de 3 niveles (reduce el ruido de
    bins vecinos) y se buscan extremos locales:
      · HVN (High Volume Node): máximo local con volumen ≥ hvn_ratio × media.
      · LVN (Low Volume Node):  mínimo local con volumen ≤ lvn_ratio × media,
        solo ENTRE dos zonas con volumen (los bordes vacíos no son nodos).
    Devuelve {"hvn": [precios], "lvn": [precios]} ordenados por precio.
    """
    p = np.asarray(price, dtype=float)
    v = np.asarray(volume, dtype=float)
    n = len(v)
    if n < 3 or v.sum() <= 0:
        return {"hvn": [], "lvn": []}
    k = np.ones(3) / 3.0
    s = np.convolve(np.pad(v, 1, mode="edge"), k, mode="valid")
    mean = float(s.mean())
    hvn, lvn = [], []
    nz = np.nonzero(v > 0)[0]
    first, last = (int(nz[0]), int(nz[-1])) if len(nz) else (0, n - 1)
    for i in range(1, n - 1):
        if s[i] >= s[i - 1] and s[i] >= s[i + 1] and s[i] >= hvn_ratio * mean:
            if s[i] > min(s[i - 1], s[i + 1]):
                hvn.append(float(p[i]))
        if first < i < last and s[i] <= s[i - 1] and s[i] <= s[i + 1] and s[i] <= lvn_ratio * mean:
            if s[i] < max(s[i - 1], s[i + 1]):
                lvn.append(float(p[i]))
    return {"hvn": hvn, "lvn": lvn}
