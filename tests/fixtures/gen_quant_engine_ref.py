"""Genera tests/fixtures/quant_engine_ref.json (Entregable 8).

    python gen_quant_engine_ref.py fetch   # congela cierres REALES de QQQ y SPY (yfinance, 5 años)
    python gen_quant_engine_ref.py compute # referencia con scipy / statsmodels (entorno aparte)

El motor no usa scipy (Smart App Control); esta referencia sí, en un venv aparte."""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "quant_engine_ref.json")


def fetch():
    import yfinance as yf
    data = {}
    for t in ("QQQ", "SPY"):
        h = yf.Ticker(t).history(period="5y", interval="1d", auto_adjust=True)
        data[t] = {d.strftime("%Y-%m-%d"): round(float(c), 6) for d, c in h["Close"].items()}
    json.dump({"source": "yfinance auto_adjust 5y", "closes": data, "ref": {}}, open(OUT, "w"), indent=0)
    print({k: len(v) for k, v in data.items()})


def compute():
    import numpy as np
    import pandas as pd
    import scipy
    import statsmodels
    import statsmodels.api as sm
    from scipy import stats
    from statsmodels.stats.diagnostic import acorr_ljungbox
    from statsmodels.tsa.stattools import acf

    fx = json.load(open(OUT))
    s = pd.Series(fx["closes"]["QQQ"]).rename(index=pd.Timestamp).sort_index()
    b = pd.Series(fx["closes"]["SPY"]).rename(index=pd.Timestamp).sort_index()
    r = np.log(s).diff().dropna().to_numpy()
    jb = stats.jarque_bera(r)
    lb = acorr_ljungbox(r, lags=[10], return_df=True)
    losses = -r
    sr = s.pct_change().dropna()
    dd = s / s.cummax() - 1
    # beta OLS de los últimos 63 rendimientos simples alineados
    rb = b.reindex(s.index).ffill(limit=3).pct_change()
    win = pd.concat([sr, rb], axis=1).dropna().iloc[-63:]
    ols = sm.OLS(win.iloc[:, 0], sm.add_constant(win.iloc[:, 1])).fit()
    ref = {
        "generator": f"scipy {scipy.__version__} · statsmodels {statsmodels.__version__}",
        "n": int(len(r)),
        "skew": float(stats.skew(r, bias=True)),
        "kurt_excess": float(stats.kurtosis(r, fisher=True, bias=True)),
        "jarque_bera": float(jb.statistic), "jarque_bera_p": float(jb.pvalue),
        "acf": [float(x) for x in acf(r, nlags=10, fft=False)[1:]],
        "ljung_box": float(lb["lb_stat"].iloc[0]), "ljung_box_p": float(lb["lb_pvalue"].iloc[0]),
        "var95": float(np.quantile(losses, 0.95)), "var99": float(np.quantile(losses, 0.99)),
        "vol_ann": float(np.std(r, ddof=1) * np.sqrt(252)),
        "max_dd": float(dd.min()), "trough": dd.idxmin().strftime("%Y-%m-%d"),
        "sharpe": float(sr.mean() / sr.std(ddof=1) * np.sqrt(252)),
        "beta63_last": float(ols.params.iloc[1]),
        "chi2_sf": [[x, k, float(stats.chi2.sf(x, k))] for x, k in ((0.5, 2), (3.0, 2), (12.0, 10), (25.0, 10), (500.0, 2), (0.01, 10), (18.3, 10))],
    }
    fx["ref"] = ref
    json.dump(fx, open(OUT, "w"), indent=0)
    print(json.dumps(ref, indent=1)[:900])


if __name__ == "__main__":
    {"fetch": fetch, "compute": compute}[sys.argv[1]]()
