"""Entregable 4 — motor de gráficos (parte del motor): temporalidades en lista
cerrada y equivalente en el instrumento del trader (D3) en Gamma/Chart/Niveles."""
from __future__ import annotations

import pandas as pd
import pytest
from fastapi import HTTPException

from api import main
from tests.test_entregable3 import _bars, _chain, _fake_options


@pytest.fixture(autouse=True)
def _limpia():
    for c in (main._CACHE, main._BARS_CACHE, main._BARS_GOOD, main._REF_CACHE):
        c.clear()
    yield
    for c in (main._CACHE, main._BARS_CACHE, main._BARS_GOOD, main._REF_CACHE):
        c.clear()


@pytest.mark.parametrize("interval,period", [("7m", "5d"), ("1m", "100y"), ("1m;drop", "1d")])
def test_chart_rechaza_temporalidades_fuera_de_lista(interval, period):
    with pytest.raises(HTTPException) as ex:
        main.chart("QQQ", interval=interval, period=period, window=24)
    assert ex.value.status_code == 422


def test_gamma_incluye_equivalente_cfd(monkeypatch):
    monkeypatch.setattr(main, "_options", _fake_options(500.0, _chain(spot=500.0)))
    gld = _bars("2026-11-24", [300.0, 301.0])
    gc = _bars("2026-11-24", [3300.0, 3311.0])
    monkeypatch.setattr(main, "_ref_bars", lambda sym: {"GLD": gld, "GC=F": gc}.get(sym))
    r = main.analyze("XAUUSD", window=10)
    assert r["cfd"]["ref"] == "GC=F" and r["cfd"]["proxy"] == "GLD"
    assert r["cfd"]["ratio"] == pytest.approx(3311.0 / 301.0)
    assert "cfd_equivalent" in r["meta"]["estimated"]


def test_sin_referencia_los_niveles_siguen(monkeypatch):
    monkeypatch.setattr(main, "_options", _fake_options(500.0, _chain(spot=500.0)))

    def boom(sym):
        raise RuntimeError("Yahoo caído")
    monkeypatch.setattr(main, "_ref_bars", boom)
    r = main.analyze("XAUUSD", window=10)
    assert r["cfd"] is None and r["levels"]
    assert any("equivalente" in w for w in r["meta"]["warnings"])


def test_acciones_sin_referencia_no_piden_nada(monkeypatch):
    monkeypatch.setattr(main, "_options", _fake_options(600.0, _chain()))
    monkeypatch.setattr(main, "_ref_bars", lambda sym: pytest.fail("no debe pedir referencia"))
    assert main.analyze("QQQ", window=10)["cfd"] is None


def test_niveles_tambien_llevan_el_equivalente(monkeypatch):
    monkeypatch.setattr(main, "_options", _fake_options(500.0, _chain(spot=500.0)))
    dia = _bars("2026-11-24", [500.0, 501.0])
    dji = _bars("2026-11-24", [50000.0, 50110.0])
    monkeypatch.setattr(main, "_ref_bars", lambda sym: {"DIA": dia, "^DJI": dji}.get(sym))
    monkeypatch.setattr(main, "_intraday_bars_fallback", lambda *a, **k: dia)
    r = main.levels_chart("US30", window=10)
    assert r["cfd"]["ratio"] == pytest.approx(50110.0 / 501.0)
    assert len(r["candles"]) == 2
