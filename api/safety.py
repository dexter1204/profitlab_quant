"""Sanitizado de mensajes de error antes de devolverlos al cliente.

Los textos de excepción de `requests` incluyen la URL completa de la petición,
y Massive/Polygon recibe la clave como `apiKey=` en la query. Cualquier
`detail=str(e)` podía, por tanto, devolver la clave al navegador (y `/api/health`
es público). Todo mensaje de error que sale del API pasa por `safe_err`.
"""

from __future__ import annotations

import os
import re

# Parámetros de query / cabeceras con credenciales.
_PATTERNS = [
    re.compile(r"(?i)\b(api[_-]?key|apikey|access[_-]?token|token|key|secret)=([^&\s'\"<>]+)"),
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"),
]

# Valores literales de secretos del entorno (por si aparecen fuera de un patrón).
_SECRET_ENVS = ("POLYGON_API_KEY", "GEXBOT_API_KEY", "JWT_SECRET", "MASSIVE_API_KEY")


def redact(text: str) -> str:
    out = _PATTERNS[0].sub(lambda m: f"{m.group(1)}=***", text)
    out = _PATTERNS[1].sub(lambda m: f"{m.group(1)} ***", out)
    for name in _SECRET_ENVS:
        val = os.environ.get(name, "").strip()
        if len(val) >= 6:
            out = out.replace(val, "***")
    return out


# Marca blanca: ningún texto que llega a la app nombra a los proveedores de
# datos, sus URLs/rutas internas ni el retraso del plan.
_VENDOR = re.compile(r"(?i)\b(?:yahoo!?(?:\s+finance|\s+direct)?|yfinance|massive|polygon(?:\.io)?|gexbot)\b(?:\s*\((?:yfinance|yahoo|vendor|direct)\))?")
_URL = re.compile(r"https?://\S+")
_PATH = re.compile(r"\s*@\s*/\S+")
_DELAY = re.compile(r"(?i)\s*[(·,]?\s*(?:con\s+)?~?\d+\s*min(?:utos)?\s+de\s+retraso\)?|\s*[(·,]?\s*retraso\s+~?\d+\s*min(?:utos)?\)?")

# Claves de `meta` que identifican al proveedor o su retraso: no salen del API.
PRIVATE_META = ("vendor", "bars_source", "bars_errors", "data_delay_min")


def white_label(text: str) -> str:
    out = _URL.sub("", _PATH.sub("", text))
    out = _DELAY.sub("", out)
    out = _VENDOR.sub("la fuente de datos", out)
    return re.sub(r"\s{2,}", " ", out).strip()


def public_meta(meta: dict) -> dict:
    """Copia de `meta` apta para el cliente (marca blanca)."""
    out = {}
    for k, v in meta.items():
        if k in PRIVATE_META:
            continue
        if isinstance(v, str):
            v = white_label(v)
        elif isinstance(v, list):
            v = [white_label(x) if isinstance(x, str) else x for x in v]
        out[k] = v
    return out


def safe_err(e: BaseException | str, limit: int | None = None) -> str:
    """Mensaje de error apto para el cliente: sin credenciales, sin proveedor y acotado."""
    s = white_label(redact(str(e)))
    return s[:limit] if limit else s
