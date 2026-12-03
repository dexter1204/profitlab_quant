"""Snapshots históricos de Options Analytics (Entregable 6).

El proveedor solo da la cadena de AHORA: para comparar el smile o el skew con
días anteriores hay que guardarlos. Cada snapshot es una foto compacta del
análisis REAL en un instante (smile por vencimiento, métricas a vencimiento
constante y totales de griegas). Nunca se rellena el pasado con modelos: si no
hay snapshot para la fecha pedida, la comparación dice "sin histórico".

Almacenamiento (PROFITLAB_SNAPSHOT_DB):
  · sqlite:///ruta/archivo.db   (por defecto ./data/options_snapshots.db)
  · mysql://user:pass@host:3306/base   (requiere PyMySQL)
  · off                          desactiva el guardado
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from urllib.parse import unquote, urlparse

import pandas as pd

_LOCK = threading.Lock()
_DDL = (
    "CREATE TABLE IF NOT EXISTS options_snapshots ("
    " id INTEGER PRIMARY KEY {auto},"
    " ticker VARCHAR(16) NOT NULL,"
    " underlying VARCHAR(16) NOT NULL,"
    " taken_at VARCHAR(32) NOT NULL,"      # ISO naive UTC
    " source VARCHAR(16) NOT NULL,"        # 'view' | 'schedule' | 'manual'
    " spot DOUBLE,"
    " summary {text} NOT NULL,"            # métricas ligeras (series históricas)
    " payload {text} NOT NULL)"
)


def _url() -> str:
    return os.environ.get("PROFITLAB_SNAPSHOT_DB", "sqlite:///data/options_snapshots.db").strip()


def enabled() -> bool:
    return _url().lower() not in ("", "off", "none", "0")


class _Store:
    def __init__(self, url: str):
        self.url = url
        u = urlparse(url)
        self.kind = "mysql" if u.scheme.startswith("mysql") else "sqlite"
        if self.kind == "sqlite":
            path = url.split("sqlite:///", 1)[1] if "sqlite:///" in url else "data/options_snapshots.db"
            if path != ":memory:":
                os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            self._sqlite = sqlite3.connect(path, check_same_thread=False)
            self._exec(_DDL.format(auto="AUTOINCREMENT", text="TEXT"))
            self._exec("CREATE INDEX IF NOT EXISTS ix_snap_t ON options_snapshots(ticker, taken_at)")
        else:
            self._u = u
            self._exec(_DDL.format(auto="AUTO_INCREMENT", text="MEDIUMTEXT").replace(
                "INTEGER PRIMARY KEY", "INT PRIMARY KEY"))
            for ddl in ("CREATE INDEX ix_snap_t ON options_snapshots(ticker, taken_at)",):
                try:
                    self._exec(ddl)
                except Exception:  # noqa: BLE001 — ya existe
                    pass

    def _mysql(self):
        import pymysql  # noqa: PLC0415 — opcional, solo con mysql://
        u = self._u
        return pymysql.connect(host=u.hostname, port=u.port or 3306, user=unquote(u.username or ""),
                               password=unquote(u.password or ""), database=u.path.lstrip("/"),
                               charset="utf8mb4", connect_timeout=8, read_timeout=15, write_timeout=15)

    def _exec(self, sql: str, args: tuple = (), fetch: bool = False):
        with _LOCK:
            if self.kind == "sqlite":
                cur = self._sqlite.execute(sql, args)
                rows = cur.fetchall() if fetch else None
                self._sqlite.commit()
                return rows
            sql = sql.replace("?", "%s")
            con = self._mysql()
            try:
                with con.cursor() as cur:
                    cur.execute(sql, args)
                    rows = cur.fetchall() if fetch else None
                con.commit()
                return rows
            finally:
                con.close()

    def save(self, ticker: str, underlying: str, taken_at: str, source: str, spot: float,
             summary: dict, payload: dict) -> None:
        js = lambda d: json.dumps(d, separators=(",", ":"))  # noqa: E731
        self._exec("INSERT INTO options_snapshots (ticker, underlying, taken_at, source, spot, summary, payload) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (ticker, underlying, taken_at, source, spot, js(summary), js(payload)))

    def last_time(self, ticker: str) -> str | None:
        r = self._exec("SELECT MAX(taken_at) FROM options_snapshots WHERE ticker = ?", (ticker,), fetch=True)
        return r[0][0] if r and r[0][0] else None

    def list(self, ticker: str, since: str, with_payload: bool = True) -> list[dict]:
        cols = "taken_at, underlying, source, spot, " + ("payload" if with_payload else "summary")
        rows = self._exec(f"SELECT {cols} FROM options_snapshots WHERE ticker = ? AND taken_at >= ? "
                          "ORDER BY taken_at", (ticker, since), fetch=True) or []
        out = []
        for r in rows:
            d = {"taken_at": r[0], "underlying": r[1], "source": r[2], "spot": r[3],
                 ("payload" if with_payload else "summary"): json.loads(r[4])}
            out.append(d)
        return out

    def nearest(self, ticker: str, target: str, before: bool = True) -> dict | None:
        """El snapshot más reciente tomado ANTES (o en) `target`."""
        r = self._exec("SELECT taken_at, underlying, source, spot, payload FROM options_snapshots "
                       "WHERE ticker = ? AND taken_at <= ? ORDER BY taken_at DESC LIMIT 1",
                       (ticker, target), fetch=True)
        if not r:
            return None
        t, u, s, sp, p = r[0]
        return {"taken_at": t, "underlying": u, "source": s, "spot": sp, "payload": json.loads(p)}


_STORE: _Store | None = None
_STORE_URL: str | None = None


def store() -> _Store | None:
    global _STORE, _STORE_URL
    if not enabled():
        return None
    url = _url()
    if _STORE is None or _STORE_URL != url:
        _STORE, _STORE_URL = _Store(url), url
    return _STORE


def min_gap_minutes() -> float:
    return float(os.environ.get("PROFITLAB_SNAPSHOT_MIN_GAP_MIN", "30"))


def due(ticker: str, now: pd.Timestamp) -> bool:
    """¿Toca guardar? Como mucho uno cada PROFITLAB_SNAPSHOT_MIN_GAP_MIN minutos
    por ticker, y solo con el mercado abierto (lun–vie 09:30–16:15 NY: tras el
    cierre la cadena no cambia y se duplicaría la foto del cierre)."""
    st = store()
    if st is None:
        return False
    ny = pd.Timestamp(now).tz_localize("UTC").tz_convert("America/New_York")
    mins = ny.hour * 60 + ny.minute
    if ny.weekday() >= 5 or not (9 * 60 + 30 <= mins <= 16 * 60 + 15):
        return False
    last = st.last_time(ticker)
    if not last:
        return True
    return (pd.Timestamp(now) - pd.Timestamp(last)).total_seconds() >= min_gap_minutes() * 60


def summary(smiles: list[dict], cm: dict, totals: dict | None) -> dict:
    """Métricas ligeras para las series históricas (sin puntos del smile)."""
    front = smiles[0] if smiles else {}
    def r(x, n=5):
        return None if x is None else round(float(x), n)
    return {"cm": cm, "front": {"expiry": front.get("expiry"), "atm_iv": r(front.get("atm_iv")),
                                "rr25": r(front.get("rr25")), "bf25": r(front.get("bf25"))},
            "totals": {k: r(v["net"], 2) for k, v in (totals or {}).items()}}


def compact(smiles: list[dict], cm: dict, totals: dict | None, max_exp: int = 8) -> dict:
    """Foto compacta (≈ 10–20 KB): redondeo a 4–5 cifras, solo lo que se compara."""
    def r(x, n=5):
        return None if x is None else round(float(x), n)
    exps = []
    for s in smiles[:max_exp]:
        p = s["points"]
        exps.append({
            "expiry": s["expiry"], "t": r(s["t"], 6), "forward": r(s["forward"], 4),
            **{k: r(s.get(k)) for k in ("atm_iv", "rr25", "bf25", "rr10", "bf10")},
            "points": [[r(p["strike"][i], 4), r(p["k"][i]), r(p["iv"][i]), r(p["delta"][i], 4)]
                       for i in range(len(p["strike"]))],
        })
    return {"v": 1, "expiries": exps}
