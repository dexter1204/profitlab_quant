"""Genera tests/fixtures/quantlib_greeks.json con QuantLib (referencia independiente).

Delta, gamma, vega, theta, rho: AnalyticEuropeanEngine (fórmulas cerradas de QuantLib).
Vanna y charm: QuantLib no las expone → diferencias centrales sobre el DELTA de QuantLib
(bump de σ y de la fecha de valoración), así la referencia sigue siendo QuantLib.
T = días / 365 con Actual365Fixed (misma base que el motor)."""
import json
import sys

import QuantLib as ql

out_path = sys.argv[1]
cases = []
for (S, K, days, r, q, vol) in [
    (100, 100, 30, 0.045, 0.0, 0.20),
    (100, 90, 30, 0.045, 0.0, 0.25),
    (100, 110, 30, 0.045, 0.0, 0.18),
    (600, 580, 7, 0.045, 0.012, 0.16),
    (600, 630, 7, 0.045, 0.012, 0.14),
    (49, 50, 140, 0.05, 0.0, 0.20),       # ejemplo de Hull
    (21000, 20500, 60, 0.04, 0.006, 0.22),
    (50, 55, 365, 0.03, 0.02, 0.40),
    (250, 240, 2, 0.045, 0.0, 0.35),
]:
    for kind in ("call", "put"):
        def engine_vals(vol_=vol, shift_days=0):
            today = ql.Date(2, 12, 2026) + shift_days
            ql.Settings.instance().evaluationDate = today
            dc = ql.Actual365Fixed()
            expiry = ql.Date(2, 12, 2026) + days
            opt = ql.VanillaOption(
                ql.PlainVanillaPayoff(ql.Option.Call if kind == "call" else ql.Option.Put, K),
                ql.EuropeanExercise(expiry))
            proc = ql.BlackScholesMertonProcess(
                ql.QuoteHandle(ql.SimpleQuote(S)),
                ql.YieldTermStructureHandle(ql.FlatForward(today, q, dc, ql.Continuous)),
                ql.YieldTermStructureHandle(ql.FlatForward(today, r, dc, ql.Continuous)),
                ql.BlackVolTermStructureHandle(ql.BlackConstantVol(today, ql.NullCalendar(), vol_, dc)))
            opt.setPricingEngine(ql.AnalyticEuropeanEngine(proc))
            return opt
        o = engine_vals()
        row = {"S": S, "K": K, "T": days / 365.0, "r": r, "q": q, "vol": vol, "kind": kind,
               "price": o.NPV(), "delta": o.delta(), "gamma": o.gamma(), "vega": o.vega(),
               "theta": o.theta(), "rho": o.rho()}
        h = 1e-4
        row["vanna"] = (engine_vals(vol + h).delta() - engine_vals(vol - h).delta()) / (2 * h)
        # charm = dΔ/dt (paso del tiempo): un día adelante y atrás.
        # Richardson (pasos de 1 y 2 días) → error O(h^4); QuantLib no admite pasos < 1 día.
        if days > 2:
            d1 = (engine_vals(shift_days=1).delta() - engine_vals(shift_days=-1).delta()) / (2 / 365.0)
            d2 = (engine_vals(shift_days=2).delta() - engine_vals(shift_days=-2).delta()) / (4 / 365.0)
            row["charm"] = (4 * d1 - d2) / 3
        cases.append(row)

json.dump({"generator": f"QuantLib {ql.__version__}", "cases": cases}, open(out_path, "w"), indent=1)
print(len(cases), "casos")
