"""Trading Terminal — capa de datos rápida: stale-while-revalidate, single-flight,
respuestas incrementales (since/v), ETag/304, gzip, precalentamiento y stream
en vivo (SSE con fan-out). Sin red: el mismo proveedor FALSO que test_terminal_data;
el stream se prueba contra un servidor uvicorn real en un hilo."""

import asyncio
import gzip
import json
import socket
import threading
import time

import numpy as np
import pandas as pd
import pytest
import requests
from fastapi.testclient import TestClient

from api import main
from api import terminal as tapi
from profitlab import terminal_data as td
from profitlab import terminal_live as live
from tests.test_terminal_data import LEAK_RE, _frame, _h, _rth_hourly, auth_env, fake  # noqa: F401

NY = "America/New_York"


def _minutes(n=120, start="2026-12-03 09:30", base=100.0):
    stamps = pd.date_range(start, periods=n, freq="min", tz=NY)
    return _frame(stamps, base + np.arange(n) * 0.1)


@pytest.fixture
def client(fake, auth_env):  # noqa: F811
    return TestClient(main.app)


# ── incremental: since / v ──────────────────────────────────────────────────
def test_since_devuelve_solo_lo_nuevo_y_v_lo_corregido(fake):  # noqa: F811
    fake.data[("AAPL", "60m")] = _rth_hourly()
    t0 = 1_000_000.0
    full = json.loads(td.bars_body("AAPL", "1h", now=t0)["body"])
    assert full["delta"] is False and len(full["bars"]) == 21 and full["from"] == full["bars"][0]["time"]
    v0, last = full["version"], full["bars"][-1]["time"]
    # Sin cambios: solo la vela en curso (time ≥ since).
    d = json.loads(td.bars_body("AAPL", "1h", since=last, v=v0, now=t0)["body"])
    assert d["delta"] is True and d["version"] == v0 and [b["time"] for b in d["bars"]] == [last]
    # La fuente corrige una vela ANTERIOR a `since` y añade una nueva.
    df = _rth_hourly()
    df.loc[len(df) - 3, "close"] = 555.0
    df = pd.concat([df, _frame(pd.DatetimeIndex([pd.Timestamp("2026-12-03 16:30", tz=NY)]), [130.0])],
                   ignore_index=True)
    fake.data[("AAPL", "60m")] = df
    td.get_bars("AAPL", "1h", now=t0 + 61)                    # vencida: refresco en segundo plano
    assert td.drain(5)
    d2 = json.loads(td.bars_body("AAPL", "1h", since=last, v=v0, now=t0 + 61)["body"])
    corrected = full["bars"][-3]["time"]
    assert d2["delta"] is True and d2["version"] != v0 and d2["from"] == corrected
    assert [b["time"] for b in d2["bars"]][0] == corrected and len(d2["bars"]) == 4
    assert d2["bars"][0]["close"] == 555.0
    # Fusión del cliente: sustituye time ≥ from → igual que pedirlo todo.
    merged = [b for b in full["bars"] if b["time"] < d2["from"]] + d2["bars"]
    assert merged == json.loads(td.bars_body("AAPL", "1h", now=t0 + 61)["body"])["bars"]
    # Versión desconocida (otro proceso o muy vieja): todo.
    d3 = json.loads(td.bars_body("AAPL", "1h", since=last, v=123, now=t0 + 61)["body"])
    assert d3["delta"] is False and len(d3["bars"]) == 22
    # since en el futuro: lista vacía con from = since (el cliente no pierde nada).
    d4 = json.loads(td.bars_body("AAPL", "1h", since=last + 10 ** 6, now=t0 + 61)["body"])
    assert d4["delta"] is True and d4["bars"] == [] and d4["from"] == last + 10 ** 6


def test_version_no_cambia_si_la_fuente_repite_lo_mismo(fake):  # noqa: F811
    fake.data[("AAPL", "60m")] = _rth_hourly()
    t0 = 1_000_000.0
    a = td.bars_body("AAPL", "1h", now=t0)
    td.get_bars("AAPL", "1h", now=t0 + 61)
    assert td.drain(5)
    b = td.bars_body("AAPL", "1h", now=t0 + 61)
    assert len(fake.calls) == 2                                  # sí se refrescó…
    assert a["version"] == b["version"] and a["etag"] == b["etag"]   # …pero nada cambió
    assert b["asof"] == int(t0 + 61)                             # la frescura sí avanza


def test_precios_redondeados_a_los_digitos_del_instrumento(fake):  # noqa: F811
    df = _rth_hourly()
    df["close"] = 4212.39990234375
    fake.data[("GC=F", "60m")] = df
    body = td.bars_body("XAUUSD", "1h")["body"].decode()
    assert "4212.39990234375" not in body and '"close":4212.4' in body
    # Uso interno (alertas): sin redondear.
    assert td.get_bars("XAUUSD", "1h")["bars"][-1]["close"] == 4212.39990234375


# ── HTTP: ETag/304, gzip, compatibilidad ────────────────────────────────────
def test_http_etag_304_y_frescura(client, fake):  # noqa: F811
    fake.data[("GC=F", "60m")] = _rth_hourly()
    h = _h()
    r = client.get("/api/terminal/bars/XAUUSD?tf=1h", headers=h)
    assert r.status_code == 200 and r.headers["etag"] and r.headers["x-asof"]
    body = r.json()
    assert {"symbol", "tf", "bars", "asof", "partial"} <= set(body)          # cliente anterior: igual
    r2 = client.get("/api/terminal/bars/XAUUSD?tf=1h", headers={**h, "If-None-Match": r.headers["etag"]})
    assert r2.status_code == 304 and r2.content == b"" and r2.headers["x-asof"] == r.headers["x-asof"]
    last = body["bars"][-1]["time"]
    d = client.get(f"/api/terminal/bars/XAUUSD?tf=1h&since={last}&v={body['version']}", headers=h)
    assert d.status_code == 200 and d.json()["delta"] is True and len(d.json()["bars"]) == 1
    assert d.headers["etag"] != r.headers["etag"]
    d2 = client.get(f"/api/terminal/bars/XAUUSD?tf=1h&since={last}&v={body['version']}",
                    headers={**h, "If-None-Match": d.headers["etag"]})
    assert d2.status_code == 304
    assert client.get("/api/terminal/bars/XAUUSD?tf=1h&since=-5", headers=h).status_code == 422
    assert not LEAK_RE.search(r.text.replace('"^', ""))


def test_http_gzip_y_cors(client, fake):  # noqa: F811
    big = _minutes(n=600)
    fake.data[("GC=F", "1m")] = big
    h = _h()
    plain = client.get("/api/terminal/bars/XAUUSD?tf=1m", headers={**h, "Accept-Encoding": "identity"})
    assert plain.status_code == 200 and "content-encoding" not in plain.headers
    with client.stream("GET", "/api/terminal/bars/XAUUSD?tf=1m", headers={**h, "Accept-Encoding": "gzip"}) as rz:
        raw = b"".join(rz.iter_raw())
        assert rz.headers["content-encoding"] == "gzip"
    assert gzip.decompress(raw) == plain.content and len(raw) < len(plain.content) / 4
    # Un delta pequeño no se comprime (no merece la pena).
    v, last = plain.json()["version"], plain.json()["bars"][-1]["time"]
    d = client.get(f"/api/terminal/bars/XAUUSD?tf=1m&since={last}&v={v}", headers={**h, "Accept-Encoding": "gzip"})
    assert "content-encoding" not in d.headers
    # Preflight CORS cacheable 24 h y cabeceras legibles por la app.
    o = client.options("/api/terminal/bars/XAUUSD?tf=1m", headers={
        "Origin": "https://profitlab-academy.com", "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization,if-none-match"})
    assert o.status_code == 200 and o.headers["access-control-max-age"] == "86400"
    g = client.get("/api/terminal/bars/XAUUSD?tf=1m", headers={**h, "Origin": "https://profitlab-academy.com"})
    exposed = g.headers.get("access-control-expose-headers", "").lower()
    assert "etag" in exposed and "x-asof" in exposed


# ── SWR, single-flight, presupuesto, frío ───────────────────────────────────
def test_swr_no_bloquea_mientras_refresca(fake):  # noqa: F811
    fake.data[("AAPL", "60m")] = _rth_hourly()
    t0 = 1_000_000.0
    td.get_bars("AAPL", "1h", now=t0)
    fake.delay = 1.0                                             # la fuente tarda 1 s
    t = time.perf_counter()
    r = td.get_bars("AAPL", "1h", now=t0 + 61)                   # vencida
    assert time.perf_counter() - t < 0.3                         # servida al instante (caché)
    assert r["asof"] == int(t0)                                  # con su frescura real
    assert td.drain(5)
    assert td.get_bars("AAPL", "1h", now=t0 + 61)["asof"] == int(t0 + 61)


def test_single_flight_un_refresco_por_serie(fake):  # noqa: F811
    fake.data[("AAPL", "60m")] = _rth_hourly()
    t0 = 1_000_000.0
    td.get_bars("AAPL", "1h", now=t0)
    fake.delay = 0.3
    th = [threading.Thread(target=lambda tf=tf: td.get_bars("AAPL", tf, now=t0 + 61)) for tf in ("1h", "2h", "4h", "1h") * 3]
    [x.start() for x in th]
    [x.join() for x in th]
    assert td.drain(5)
    assert len(fake.calls) == 2                                  # historial + UN refresco de cola


def test_en_frio_espera_con_tope(fake, monkeypatch):  # noqa: F811
    fake.data[("AAPL", "60m")] = _rth_hourly()
    fake.delay = 1.0
    monkeypatch.setattr(td, "COLD_WAIT", 0.2)
    t = time.perf_counter()
    with pytest.raises(td.Unavailable):
        td.get_bars("AAPL", "1h")
    assert time.perf_counter() - t < 0.8
    assert td.drain(5)                                           # la descarga siguió en segundo plano
    assert td.get_bars("AAPL", "1h")["bars"]                     # la siguiente petición ya la tiene
    assert len(fake.calls) == 1


def test_presupuesto_total_de_la_cadena_de_cargadores(monkeypatch):
    calls = []

    def slow(to):
        calls.append(to)
        time.sleep(0.6)
        raise RuntimeError("sin datos")

    monkeypatch.setattr(td.DefaultProvider, "_loaders", lambda self, *a: [slow, slow, slow, slow])
    t = time.perf_counter()
    with pytest.raises(RuntimeError):
        td.DefaultProvider().get_bars("GC=F", "1m", "1d", budget=1.5)
    assert time.perf_counter() - t < 2.0 and len(calls) == 2     # 2 de 4: se acabó el presupuesto
    assert all(c <= 10 for c in calls)


def test_cola_pequena_y_profundo_poco_frecuente():
    assert td.TIMEFRAMES["1m"].tail == "1d"
    assert all(td.TIMEFRAMES[k].tail == "2d" for k in ("5m", "15m", "30m", "1h", "4h"))
    assert td.DEEP_TTL_INTRADAY >= 3 * 3600 and td.DEEP_TTL_DAILY >= 12 * 3600
    e = td._Series(df=pd.DataFrame({"time": [0]}), deep_at=0.0, tail_at=0.0)
    tf = td.TIMEFRAMES["1m"]
    assert td._needs(e, tf, 10.0) is None
    assert td._needs(e, tf, 25.0) == "tail"
    assert td._needs(e, tf, 7 * 3600.0) == "deep"                 # parada mucho tiempo: sin huecos


def test_cotizacion_sale_de_la_serie_del_grafico(fake):  # noqa: F811
    fake.data[("GC=F", "1m")] = _minutes(n=60, start="2026-12-02 15:00").pipe(
        lambda a: pd.concat([a, _minutes(n=60, start="2026-12-03 09:30", base=200.0)], ignore_index=True))
    td.get_bars("XAUUSD", "1m")
    calls = len(fake.calls)
    q = td.get_quotes(["XAUUSD"])
    assert len(fake.calls) == calls                              # ninguna descarga aparte
    assert q[0]["last"] == pytest.approx(205.9) and q[0]["change"] == pytest.approx(205.9 - 105.9)


# ── precalentamiento ────────────────────────────────────────────────────────
def test_precalentamiento_no_bloquea_el_arranque(fake, monkeypatch):  # noqa: F811
    fake.data[("GC=F", "60m")] = _rth_hourly()
    fake.data[("^NDX", "60m")] = _rth_hourly()
    fake.delay = 0.5
    monkeypatch.setenv("TERMINAL_WARM_SYMBOLS", "XAUUSD,NAS100,ZZZZZZZ")
    monkeypatch.setenv("TERMINAL_WARM_TFS", "1h,4h,7m")
    assert live.warm_list() == [("XAUUSD", "1h"), ("XAUUSD", "4h"), ("NAS100", "1h"), ("NAS100", "4h"),
                                ("ZZZZZZZ", "1h"), ("ZZZZZZZ", "4h")]
    t = time.perf_counter()
    live.start()
    try:
        assert time.perf_counter() - t < 0.1                     # el arranque no espera a la fuente
        deadline = time.time() + 10
        while not live._warm_state["done"] and time.time() < deadline:
            time.sleep(0.05)
        assert live._warm_state["ok"] == 4 and live._warm_state["failed"] == 2
        fake.delay = 0.0
        n = len(fake.calls)
        td.get_bars("XAUUSD", "4h")
        assert len(fake.calls) == n                              # ya estaba en caché
    finally:
        live.stop()
        live._warm_state.update(done=False, ok=0, failed=0, seconds=None)


# ── stream: hub (fan-out y límites) ─────────────────────────────────────────
def test_hub_limites_por_usuario_y_conexion(fake, monkeypatch):  # noqa: F811
    fake.data[("GC=F", "60m")] = _rth_hourly()
    monkeypatch.setattr(live, "PER_USER", 2)

    async def go():
        hub = live.Hub()
        a = await hub.subscribe("u1", [("XAUUSD", "1h")], [])
        b = await hub.subscribe("u1", [("XAUUSD", "1h")], [])
        with pytest.raises(live.Busy):
            await hub.subscribe("u1", [("XAUUSD", "1h")], [])
        c = await hub.subscribe("u2", [("XAUUSD", "1h")], [])       # otro usuario sí entra
        hub.unsubscribe(a)
        d = await hub.subscribe("u1", [("XAUUSD", "1h")], [])       # libera hueco
        for s in (b, c, d):
            hub.unsubscribe(s)
        return hub.stats()

    assert asyncio.run(go())["connections"] == 0


def test_hub_fan_out_un_calculo_para_todos(fake):  # noqa: F811
    fake.data[("GC=F", "1m")] = _minutes()
    t0 = time.time()
    td.get_bars("XAUUSD", "1m", now=t0)

    async def go():
        hub = live.Hub()
        calls = []
        orig = hub._frame_event
        hub._frame_event = lambda s, tf, initial=False: (calls.append(initial), orig(s, tf, initial))[1]
        subs = [await hub.subscribe(f"u{i}", [("XAUUSD", "1m")], ["XAUUSD"]) for i in range(3)]
        hello = [s.queue.get_nowait() for s in subs]
        assert all(m.startswith(b"event: bar") for m in hello)
        while not subs[0].queue.empty():                          # cotización inicial
            [s.queue.get_nowait() for s in subs]
        n_fetch = len(fake.calls)
        df = _minutes()
        df.loc[len(df) - 1, "close"] = 999.0
        fake.data[("GC=F", "1m")] = df
        td.get_bars("XAUUSD", "1m", now=t0 + 30)                 # refresco (segundo plano)
        msgs = [await asyncio.wait_for(s.queue.get(), 5) for s in subs]
        assert len(fake.calls) == n_fetch + 1                     # UNA descarga para 3 clientes
        assert calls.count(False) == 1                            # y UN cálculo del evento
        assert len(set(msgs)) == 1 and msgs[0].startswith(b"event: bar")
        data = json.loads(msgs[0].split(b"data: ", 1)[1])
        assert data["bars"][-1]["close"] == 999.0 and data["base"] is not None
        assert data["asof"] == int(t0 + 30) and data["upd"] <= data["pub"]
        for s in subs:
            hub.unsubscribe(s)

    asyncio.run(go())
    td.drain(5)


# ── stream: HTTP real (uvicorn en un hilo) ──────────────────────────────────
def test_stream_auth_y_validacion(client, fake):  # noqa: F811
    fake.data[("GC=F", "1m")] = _minutes()
    assert client.get("/api/terminal/stream?frames=XAUUSD:1m").status_code == 401
    assert client.get("/api/terminal/stream?frames=XAUUSD:1m", headers=_h(("noticias",))).status_code == 403
    assert client.get("/api/terminal/stream?frames=XAUUSD:7m", headers=_h()).status_code == 422
    assert client.get("/api/terminal/stream", headers=_h()).status_code == 422
    many = ",".join(f"{s}:1m" for s in list(td.CATALOG)[: live.MAX_FRAMES + 1])
    assert client.get(f"/api/terminal/stream?frames={many}", headers=_h()).status_code == 422


@pytest.fixture
def server(fake, auth_env, monkeypatch):  # noqa: F811
    import uvicorn
    monkeypatch.setattr(tapi, "HEARTBEAT_S", 0.5)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    deadline = time.time() + 10
    while not srv.started and time.time() < deadline:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    th.join(5)


def _reader(url, headers, out, stop):
    with requests.get(url, headers=headers, stream=True, timeout=15) as r:
        out.append(("status", r.status_code, r.headers.get("content-type", "")))
        ev = None
        for line in r.iter_lines(decode_unicode=True):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                out.append((ev, json.loads(line[5:]), time.time()))
            if stop.is_set():
                return


def test_stream_fan_out_a_dos_clientes_http(server, fake, monkeypatch):  # noqa: F811
    fake.data[("GC=F", "1m")] = _minutes()
    t0 = time.time()
    td.get_bars("XAUUSD", "1m", now=t0)
    url = f"{server}/api/terminal/stream?frames=XAUUSD:1m&quotes=XAUUSD"
    stop = threading.Event()
    outs = [[], []]
    ths = [threading.Thread(target=_reader, args=(url, _h(sub=f"u{i}"), outs[i], stop), daemon=True) for i in range(2)]
    [x.start() for x in ths]
    deadline = time.time() + 10
    while time.time() < deadline and not all(any(e[0] == "bar" for e in o) for o in outs):
        time.sleep(0.05)
    for o in outs:
        assert o[0][0] == "status" and o[0][1] == 200 and o[0][2].startswith("text/event-stream")
    n_fetch = len(fake.calls)
    df = _minutes()
    df.loc[len(df) - 1, "close"] = 777.0
    fake.data[("GC=F", "1m")] = df
    td.get_bars("XAUUSD", "1m", now=t0 + 30)                     # el refresco cambia la vela en curso
    deadline = time.time() + 10
    got = lambda o: [e for e in o if e[0] == "bar" and e[1]["bars"] and e[1]["bars"][-1]["close"] == 777.0]  # noqa: E731
    while time.time() < deadline and not all(got(o) for o in outs):
        time.sleep(0.05)
    deadline = time.time() + 3                                    # latido (sin datos que enviar)
    while time.time() < deadline and not all(any(e[0] == "ping" for e in o) for o in outs):
        time.sleep(0.05)
    stop.set()
    assert all(got(o) for o in outs), outs
    assert len(fake.calls) == n_fetch + 1                         # una descarga, dos clientes
    a, b = got(outs[0])[0][1], got(outs[1])[0][1]
    assert a["version"] == b["version"] and a["bars"] == b["bars"] and a["pub"] == b["pub"]
    assert all(any(e[0] == "ping" for e in o) for o in outs)      # latido
    assert any(e[0] == "quote" and e[1]["symbol"] == "XAUUSD" for e in outs[0])
    text = json.dumps([e[1] for o in outs for e in o if e[0] != "status"])
    assert not LEAK_RE.search(text.replace('"^', ""))
    [x.join(3) for x in ths]
    td.drain(5)


def test_stream_conexiones_por_usuario_http(server, fake, monkeypatch):  # noqa: F811
    fake.data[("GC=F", "1m")] = _minutes()
    td.get_bars("XAUUSD", "1m")
    monkeypatch.setattr(live, "PER_USER", 1)
    url = f"{server}/api/terminal/stream?frames=XAUUSD:1m"
    stop = threading.Event()
    out = []
    th = threading.Thread(target=_reader, args=(url, _h(sub="solo"), out, stop), daemon=True)
    th.start()
    deadline = time.time() + 10
    while time.time() < deadline and not any(e[0] == "bar" for e in out):
        time.sleep(0.05)
    r = requests.get(url, headers=_h(sub="solo"), timeout=5)
    assert r.status_code == 429 and r.headers.get("retry-after")
    stop.set()
    th.join(3)


# ── hora REAL del dato (bar_time) y zona del instrumento ────────────────────
def test_bar_time_es_la_hora_real_de_la_vela_no_la_de_la_consulta(fake):  # noqa: F811
    # Descarga de cotización: velas de 15m en hora de NY (con zona).
    stamps = pd.DatetimeIndex([pd.Timestamp(x, tz=NY) for x in ("2026-12-02 15:45", "2026-12-03 09:30", "2026-12-03 09:45")])
    fake.data[("GC=F", "15m")] = _frame(stamps, [100.0, 101.0, 102.0])
    q = td.get_quotes(["XAUUSD"], now=1_900_000_000.0)[0]
    real = int(pd.Timestamp("2026-12-03 09:45", tz=NY).timestamp())        # 14:45 UTC
    assert q["bar_time"] == real and q["bar_s"] == 900
    assert q["asof"] == 1_900_000_000                                       # asof se mantiene (consulta)
    # Sin zona = hora de NY (convención del motor), nunca la hora de pared leída como UTC.
    naive = fake.data[("GC=F", "15m")].assign(ts=stamps.tz_localize(None))
    assert td.quote_from_intraday(td.CATALOG["XAUUSD"], naive, 1.0)["bar_time"] == real
    # Índice europeo: la hora de pared es la de Berlín.
    berlin = pd.DatetimeIndex([pd.Timestamp("2026-12-03 10:00", tz="Europe/Berlin"), pd.Timestamp("2026-12-03 10:15", tz="Europe/Berlin")])
    qb = td.quote_from_intraday(td.CATALOG["GER40"], _frame(berlin, [1.0, 2.0]), 1.0)
    assert qb["bar_time"] == int(pd.Timestamp("2026-12-03 09:15", tz="UTC").timestamp())


def test_bar_time_en_velas_stream_y_cotizacion_de_la_serie(fake):  # noqa: F811
    fake.data[("GC=F", "1m")] = _minutes(n=30, start="2026-12-03 09:30")
    head = json.loads(td.bars_body("XAUUSD", "1m")["body"])
    last_wall = head["bars"][-1]["time"]                                    # 09:59 de pared (NY)
    real = int(pd.Timestamp("2026-12-03 09:59", tz=NY).timestamp())
    assert head["bar_time"] == real and real != last_wall and head["bar_s"] == 60
    st = td.peek_frame("XAUUSD", "1m")
    assert st["head"]["bar_time"] == real                                   # mismo campo en el stream
    q = td.quote_peek("XAUUSD")                                             # cotización desde la serie
    assert q["bar_time"] == real
    # La zona sale en el catálogo (el front no copia la lista a mano).
    assert td.CATALOG["GER40"].public()["tz"] == "Europe/Berlin" and td.CATALOG["BTCUSD"].public()["tz"] == NY
