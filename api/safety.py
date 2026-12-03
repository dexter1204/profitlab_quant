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


def safe_err(e: BaseException | str, limit: int | None = None) -> str:
    """Mensaje de error apto para el cliente: sin credenciales y acotado."""
    s = redact(str(e))
    return s[:limit] if limit else s
