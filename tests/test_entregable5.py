"""Entregable 5 — parte del motor: cotizaciones de la watchlist y volumen en las
velas de Volume Profile y Niveles (para VWAP/OBV en la app)."""
from __future__ import annotations

import pandas as pd
import pytest
from fastapi import HTTPException

from api import main
from profitlab import quotes
from tests.test_entregable3 import _bars, _chain, _fake_options


@pytest.fixture(autouse=True)
def _limpia():
    quotes._CACHE.clear()
    for c in (main._CACHE, main._BARS_CACHE, main._BARS_GOOD, main._REF_CACHE):
        c.clear()
    yield
    quotes._CACHE.clear()


def _closes(*vals, end="2026-12-02"):
    return pd.Series(vals, index=pd.date_range(end=end, periods=len(vals), freq="B"))


def test_cada_simbolo_se_cotiza_en_lo_que_ve_el_trader():
    assert quotes.yahoo_symbol("US30") == ("^DJI", "Dow Jones")
    assert quotes.yahoo_symbol("ES")[0] == "ES=F"
    assert quotes.yahoo_symbol("XAUUSD")[0] == "GC=F"
    assert quotes.yahoo_symbol("SPX")[0] == "^GSPC"
    assert quotes.yahoo_symbol("VIX")[0] == "^VIX"
    assert quotes.yahoo_symbol("BRK.B") == ("BRK-B", "BRK.B")
    assert quotes.yahoo_symbol("qqq") == ("QQQ", "QQQ")


def test_variacion_con_ultimo_y_cierre_anterior():
    calls = []

    def fake(ysyms):
        calls.append(ysyms)
        return {"QQQ": _closes(600.0, 606.0), "^DJI": _closes(50000.0, 49500.0)}

    rows = quotes.get_quotes(["QQQ", "US30"], download=fake, now=1000.0)
    q, d = rows
    assert q["last"] == 606.0 and q["prev_close"] == 600.0
    assert q["change"] == pytest.approx(6.0) and q["change_pct"] == pytest.approx(1.0)
    assert q["date"] == "2026-12-02"
    assert d["symbol"] == "US30" and d["source_symbol"] == "^DJI" and d["change_pct"] == pytest.approx(-1.0)
    assert calls == [["QQQ", "^DJI"]], "una sola descarga por lote"
    # Dentro del TTL no se vuelve a descargar; pasado el TTL sí.
    quotes.get_quotes(["QQQ"], download=lambda y: pytest.fail("debía salir de la caché"), now=1000.0 + quotes.TTL - 1)
    quotes.get_quotes(["QQQ"], download=fake, now=1000.0 + quotes.TTL + 1)
    assert len(calls) == 2


def test_sin_dato_no_se_inventa():
    rows = quotes.get_quotes(["QQQ", "SPY"], download=lambda y: {"QQQ": _closes(600.0)}, now=1.0)
    assert rows[0]["error"] and "last" not in rows[0]
    assert rows[1]["error"] and "last" not in rows[1]
    assert not quotes._CACHE, "los errores no se cachean"

    def boom(y):
        raise RuntimeError("Yahoo caído")
    r = quotes.get_quotes(["QQQ"], download=boom, now=2.0)[0]
    assert "proveedor no disponible" in r["error"]


def test_parse_symbols_valida_y_acota():
    assert quotes.parse_symbols("qqq, US30,spy,qqq,,") == ["QQQ", "US30", "SPY"]
    for bad in ["", "QQQ;DROP", "../etc", "A" * 13, ",".join(f"S{i}" for i in range(41))]:
        with pytest.raises(ValueError):
            quotes.parse_symbols(bad)


def test_endpoint_quotes_422_con_simbolos_invalidos():
    with pytest.raises(HTTPException) as ex:
        main.quotes(symbols="QQQ,<script>")
    assert ex.value.status_code == 422


def test_endpoint_quotes(monkeypatch):
    monkeypatch.setattr(quotes, "_download_daily", lambda y: {"SPY": _closes(680.0, 681.7)})
    r = main.quotes(symbols="SPY")
    assert r["quotes"][0]["last"] == 681.7 and "vendor" not in r["meta"]


def test_velas_de_niveles_llevan_volumen(monkeypatch):
    monkeypatch.setattr(main, "_options", _fake_options(600.0, _chain()))
    raw = _bars(pd.Timestamp.now(tz="America/New_York").strftime("%Y-%m-%d"), [600.0, 601.0, 602.0])
    monkeypatch.setattr(main, "_intraday_bars_fallback", lambda *a, **k: raw)
    monkeypatch.setattr(main, "_check_fresh", lambda bars: None)
    r = main.levels_chart("QQQ", window=10)
    assert r["candles"], "hay velas"
    assert all("volume" in c for c in r["candles"])
    assert sum(c["volume"] or 0 for c in r["candles"]) > 0


def test_marca_blanca_sin_proveedor_ni_retraso():
    from api.safety import public_meta, safe_err, white_label
    for t in ("Barras de QQQ desde Yahoo (yfinance): el plan de Massive no entrega las velas.",
              "Polygon 429 (rate limit) @ /v3/snapshot/options/SPY?apiKey=abc",
              "No intraday bars for 'QQQ' (Yahoo direct): x",
              "GET https://query1.finance.yahoo.com/v8/finance/chart/ES=F failed",
              "Datos del proveedor con 15 min de retraso."):
        out = white_label(t).lower()
        assert not any(v in out for v in ("yahoo", "yfinance", "massive", "polygon", "/v3/", "http", "retraso"))
    assert "massive" not in safe_err(RuntimeError("Massive 500")).lower()
    m = public_meta({"vendor": "polygon", "bars_source": "yfinance", "bars_errors": ["x"],
                     "data_delay_min": 15, "warnings": ["Velas desde Yahoo"], "spot": 1.0})
    assert set(m) == {"warnings", "spot"} and "yahoo" not in m["warnings"][0].lower()
