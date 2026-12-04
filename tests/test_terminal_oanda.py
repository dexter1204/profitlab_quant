"""Trading Terminal — proveedor OANDA (profitlab/terminal_oanda.py). Sin red:
un cliente OANDA falso sirve velas fijas y uno por defecto falso, el resto."""

import json

import numpy as np
import pandas as pd
import pytest

from profitlab import terminal_data as td
from profitlab import terminal_oanda as to


def _candle(t: str, o, h, l, c, v=10, complete=True):
    return {"time": t, "volume": v, "complete": complete, "mid": {"o": str(o), "h": str(h), "l": str(l), "c": str(c)}}


class FakeClient:
    """Imita OandaClient.candles: velas de 1 min seguidas hasta 'ahora', con paginación por `to`."""

    def __init__(self, end="2026-12-04T05:30:00Z", unsupported=()):
        self.end = pd.Timestamp(end)
        self.calls = []
        self.unsupported = set(unsupported)

    def candles(self, instrument, granularity, count, to=None):
        self.calls.append((instrument, granularity, count, to))
        if instrument in self.unsupported:
            raise LookupError("instrumento no disponible")
        step = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "D": 86400}[granularity]
        last = pd.Timestamp(to) if to else self.end
        last = last.floor(f"{step}s")
        times = [last - pd.Timedelta(seconds=step * k) for k in range(count)][::-1]
        base = 3700.0 if instrument == "XAU_USD" else 1.08
        return [_candle(t.isoformat().replace("+00:00", "Z"), base, base + 1, base - 1, base + 0.5, complete=(i < count - 1))
                for i, t in enumerate(times)]


class FakeDefault:
    name = "default"

    def __init__(self):
        self.calls = []

    def symbol_for(self, inst):
        return inst.provider_symbol

    def get_bars(self, symbol, interval, period):
        self.calls.append((symbol, interval, period))
        stamps = pd.date_range("2026-12-03 09:30", periods=30, freq="1min", tz="America/New_York")
        return pd.DataFrame({"ts": stamps, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 5.0})

    def get_quote(self, symbols):
        return {s: self.get_bars(s, "15m", "5d") for s in symbols}


@pytest.fixture()
def oanda(monkeypatch):
    client, fb = FakeClient(), FakeDefault()
    prov = to.OandaProvider(client=client, fallback=fb)
    td.register_provider("oanda_test", lambda: prov)
    monkeypatch.setenv("TERMINAL_PROVIDER", "oanda_test")
    td._provider_inst.pop("oanda_test", None)
    td.clear_cache()
    yield prov, client, fb
    td._provider_inst.pop("oanda_test", None)
    td.clear_cache()


def test_velas_oanda_a_dataframe_y_hora_de_pared():
    df = to.candles_to_frame([_candle("2026-12-04T05:30:00.000000000Z", 1, 2, 0.5, 1.5)], daily=False)
    assert list(df.columns) == ["ts", "open", "high", "low", "close", "volume"]
    wall = td.to_wall(df, td.NY, False, True, 60)
    # 05:30 UTC = 00:30 en Nueva York (diciembre, UTC−5) como hora de pared.
    assert pd.Timestamp(int(wall["time"].iloc[0]), unit="s") == pd.Timestamp("2026-12-04 00:30")
    assert float(wall["close"].iloc[0]) == 1.5


def test_vela_diaria_17h_es_la_sesion_del_dia_siguiente():
    # La vela diaria que abre el miércoles 2 a las 17:00 NY (22:00 UTC) es la del jueves 3.
    df = to.candles_to_frame([_candle("2026-12-02T22:00:00.000000000Z", 1, 2, 0.5, 1.5)], daily=True)
    wall = td.to_wall(df, td.NY, True, False)
    assert pd.Timestamp(int(wall["time"].iloc[0]), unit="s") == pd.Timestamp("2026-12-03")


def test_simbolos_cubiertos_y_resto_por_defecto(oanda):
    prov, _, _ = oanda
    assert prov.symbol_for(td.resolve("XAUUSD")) == "oanda:XAU_USD"
    assert prov.symbol_for(td.resolve("NAS100")) == "oanda:NAS100_USD"
    assert prov.symbol_for(td.resolve("AAPL")) == "AAPL"          # acciones: fuente por defecto
    assert prov.symbol_for(td.resolve("BTCUSD")) == "BTC-USD"     # cripto: fuente por defecto


def test_sin_token_todo_va_a_la_fuente_por_defecto(monkeypatch):
    monkeypatch.delenv("OANDA_API_TOKEN", raising=False)
    prov = to.OandaProvider(fallback=FakeDefault())
    assert prov.client is None
    assert prov.symbol_for(td.resolve("XAUUSD")) == "GC=F"


def test_paginacion_del_historial_profundo(oanda):
    prov, client, _ = oanda
    df = prov.get_bars("oanda:XAU_USD", "1m", "7d")
    # 7 días de 1 min = 10.080 velas → 3 páginas (5000 + 5000 + 80), sin huecos ni repetidas.
    assert len(df) == 10080
    assert df["ts"].is_monotonic_increasing and df["ts"].is_unique
    assert [c[2] for c in client.calls] == [5000, 5000, 80]
    assert client.calls[0][3] is None and client.calls[1][3] is not None


def test_get_bars_del_terminal_usa_oanda_y_lo_marca_en_blanco(oanda):
    _, client, fb = oanda
    r = td.get_bars("XAUUSD", "15m")
    assert r["symbol"] == "XAUUSD" and len(r["bars"]) > 100
    assert abs(r["bars"][-1]["close"] - 3700.5) < 1e-9                 # precio de OANDA (oro al contado)
    assert any(c[0] == "XAU_USD" and c[1] == "M15" for c in client.calls)
    assert not fb.calls                                                # no tocó la fuente por defecto
    text = json.dumps(r).lower()
    assert "oanda" not in text and "xau_usd" not in text               # marca blanca
    # La última vela llega hasta «ahora» (05:30 UTC = 00:30 NY): sin retraso añadido.
    assert pd.Timestamp(r["bars"][-1]["time"], unit="s") == pd.Timestamp("2026-12-04 00:30")


def test_acciones_siguen_en_la_fuente_por_defecto(oanda):
    _, client, fb = oanda
    r = td.get_bars("AAPL", "1m")
    assert r["bars"] and fb.calls and fb.calls[0][0] == "AAPL"
    assert not any(c[0] == "AAPL" for c in client.calls)


def test_instrumento_no_disponible_pasa_a_la_fuente_por_defecto(oanda):
    prov, client, fb = oanda
    client.unsupported.add("XAU_USD")
    df = prov.get_bars("oanda:XAU_USD", "15m", "60d")
    assert len(df) and fb.calls and fb.calls[0][0] == "GC=F"           # misma petición, por defecto
    assert prov.symbol_for(td.resolve("XAUUSD")) == "GC=F"             # y queda marcado una hora


def test_cotizaciones_mezcladas(oanda):
    prov, _, _ = oanda
    q = prov.get_quote(["oanda:XAU_USD", "AAPL"])
    assert set(q) == {"oanda:XAU_USD", "AAPL"}
    assert str(q["oanda:XAU_USD"]["ts"].dt.tz) == "America/New_York"
