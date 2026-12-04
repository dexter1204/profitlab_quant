"""Trading Terminal — proveedor Massive (profitlab/terminal_massive.py). Sin red:
un GET falso sirve agregados y una fuente por defecto falsa, el resto."""

import json

import pandas as pd
import pytest

from profitlab import terminal_data as td
from profitlab import terminal_massive as tm

NOW = pd.Timestamp("2026-12-04T05:30:00Z").timestamp()


class FakeGet:
    """Imita polygon._get: velas de `step` segundos que acaban en `end`; pagina con next_url."""

    def __init__(self, end=NOW, page=None, forbidden=()):
        self.end, self.page, self.forbidden, self.calls = end, page, set(forbidden), []

    def __call__(self, path, params=None):
        self.calls.append((path, params))
        if path.startswith("http"):
            return {"results": self._rows(self.page, offset=self.page), "status": "OK"}
        ticker = path.split("/")[4]
        if ticker in self.forbidden:
            raise RuntimeError("Polygon 403 @ …: NOT_AUTHORIZED")
        mult, span = path.split("/")[6], path.split("/")[7]
        self.step = int(mult) * {"minute": 60, "hour": 3600, "day": 86400}[span]
        n = 300
        if self.page:
            return {"results": self._rows(self.page, offset=0), "status": "OK", "next_url": "https://api.example/next?cursor=x"}
        return {"results": self._rows(n), "status": "OK"}

    def _rows(self, n, offset=0):
        last = int(self.end // self.step * self.step)
        ts = [last - self.step * (k + offset) for k in range(n)][::-1]
        return [{"t": t * 1000, "o": 4200.0, "h": 4201.0, "l": 4199.0, "c": 4200.5, "v": 7} for t in ts]


class FakeDefault:
    name = "default"

    def __init__(self, end="2026-12-04 00:20"):
        self.end, self.calls = end, []

    def symbol_for(self, inst):
        return inst.provider_symbol

    def get_bars(self, symbol, interval, period):
        self.calls.append((symbol, interval, period))
        stamps = pd.date_range(end=self.end, periods=50, freq="1min", tz="America/New_York")
        return pd.DataFrame({"ts": stamps, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 5.0})

    def get_quote(self, symbols):
        return {s: self.get_bars(s, "15m", "5d") for s in symbols}


def _prov(get=None, fb=None):
    return tm.MassiveProvider(get=get or FakeGet(), fallback=fb or FakeDefault(), now=lambda: NOW)


@pytest.fixture()
def massive(monkeypatch):
    get, fb = FakeGet(), FakeDefault()
    prov = _prov(get, fb)
    td.register_provider("massive_test", lambda: prov)
    monkeypatch.setenv("TERMINAL_PROVIDER", "massive_test")
    td._provider_inst.pop("massive_test", None)
    td.clear_cache()
    yield prov, get, fb
    td._provider_inst.pop("massive_test", None)
    td.clear_cache()


def test_agregados_a_dataframe():
    df = tm.aggs_to_frame([{"t": 1796362200000, "o": 1, "h": 2, "l": 0.5, "c": 1.5, "v": 3}, {"t": "x"}])
    assert list(df.columns) == ["ts", "open", "high", "low", "close", "volume"] and len(df) == 1
    assert str(df["ts"].dt.tz) == "UTC"


def test_solo_metales_y_forex_van_a_massive():
    prov = _prov()
    assert prov.symbol_for(td.resolve("XAUUSD")) == "massive:C:XAUUSD"
    assert prov.symbol_for(td.resolve("EURUSD")) == "massive:C:EURUSD"
    for sym, default in (("NAS100", None), ("BTCUSD", "BTC-USD"), ("AAPL", "AAPL")):
        got = prov.symbol_for(td.resolve(sym))
        assert not got.startswith("massive:") and (default is None or got == default)


def test_sin_clave_no_cambia_nada(monkeypatch):
    monkeypatch.delenv("POLYGON_API_KEY", raising=False)
    prov = tm.MassiveProvider(fallback=FakeDefault())
    assert prov.symbol_for(td.resolve("XAUUSD")) == "GC=F"


def test_en_tiempo_real_usa_massive_y_marca_blanca(massive):
    _, get, fb = massive
    r = td.get_bars("XAUUSD", "15m")
    assert r["bars"] and abs(r["bars"][-1]["close"] - 4200.5) < 1e-9
    assert not fb.calls
    assert "/C:XAUUSD/range/15/minute/" in get.calls[0][0]
    text = json.dumps(r).lower()
    assert "massive" not in text and "c:xauusd" not in text
    # 05:30 UTC = 00:30 en Nueva York: la última vela llega hasta «ahora».
    assert pd.Timestamp(r["bars"][-1]["time"], unit="s") == pd.Timestamp("2026-12-04 00:30")


def test_plan_atrasado_sirve_la_fuente_por_defecto():
    # Plan que solo da hasta el cierre de ayer (6 h de atraso): gana la fuente por defecto.
    get = FakeGet(end=NOW - 6 * 3600)
    fb = FakeDefault()
    prov = _prov(get, fb)
    df = prov.get_bars("massive:C:XAUUSD", "1m", "7d")
    assert fb.calls and fb.calls[0][0] == "GC=F" and float(df["close"].iloc[-1]) == 100.5
    # Durante 10 min ya no se consulta Massive para ESE instrumento, en ninguna temporalidad.
    n = len(get.calls)
    prov.get_bars("massive:C:XAUUSD", "1m", "2d")
    prov.get_bars("massive:C:XAUUSD", "1d", "max")
    assert len(get.calls) == n and len(fb.calls) == 3
    # Otro instrumento sí se vuelve a consultar.
    prov.get_bars("massive:C:EURUSD", "1m", "2d")
    assert len(get.calls) == n + 1


def test_diario_del_dia_anterior_con_defecto_al_dia_usa_defecto():
    # Diario que acaba ayer (UTC) y la fuente por defecto ya tiene la sesión de hoy.
    get = FakeGet(end=NOW - 86400)
    fb = FakeDefault(end="2026-12-04 00:20")
    df = _prov(get, fb).get_bars("massive:C:XAUUSD", "1d", "max")
    assert fb.calls and float(df["close"].iloc[-1]) == 100.5


def test_diario_de_hoy_se_queda_en_massive():
    fb = FakeDefault()
    df = _prov(FakeGet(), fb).get_bars("massive:C:XAUUSD", "1d", "max")
    assert not fb.calls and float(df["close"].iloc[-1]) == 4200.5


def test_atrasado_pero_por_defecto_aun_mas_viejo_se_queda_massive():
    get = FakeGet(end=NOW - 3600)                      # fin de semana: ambos parados
    fb = FakeDefault(end="2026-12-03 18:00")
    df = _prov(get, fb).get_bars("massive:C:XAUUSD", "1m", "7d")
    assert float(df["close"].iloc[-1]) == 4200.5


def test_sin_permiso_pasa_a_la_fuente_por_defecto():
    fb = FakeDefault()
    df = _prov(FakeGet(forbidden={"C:XAUUSD"}), fb).get_bars("massive:C:XAUUSD", "15m", "60d")
    assert len(df) and fb.calls[0][0] == "GC=F"


def test_paginacion_con_next_url():
    get = FakeGet(page=200)
    df = _prov(get).get_bars("massive:C:EURUSD", "1m", "7d")
    assert len(df) == 400 and df["ts"].is_unique and df["ts"].is_monotonic_increasing
    assert get.calls[1][0].startswith("http") and get.calls[1][1] is None


def test_cotizaciones_mezcladas(massive):
    prov, _, _ = massive
    q = prov.get_quote(["massive:C:XAUUSD", "AAPL"])
    assert set(q) == {"massive:C:XAUUSD", "AAPL"}
    assert str(q["massive:C:XAUUSD"]["ts"].dt.tz) == "Europe/London"
