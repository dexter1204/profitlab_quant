# Metodología del motor cuantitativo ProfitLab

Versión de cálculo: **`2026.12.11-f2`** (se devuelve en `meta.calc_version` de cada respuesta).
Todos los cálculos se hacen en este backend; web, iOS y Android solo dibujan lo que devuelve la API, así que las cifras son idénticas en las tres plataformas.

## Flujo de datos

```
Proveedor (Massive/Polygon · respaldo Yahoo)
 → Validación (vencimientos vigentes, IV presente, OI, barras sin duplicados ni OHLC incoherente)
 → Normalización de instrumento (profitlab/instruments.py)
 → Cálculo (profitlab/exposures.py, volume_profile.py, api/main.py)
 → Caché por instrumento (30 s; cadena 90 s con clave por spot y ventana)
 → API REST con `meta`
 → Web / iOS / Android
```

## Metadatos de cada respuesta (`meta`)

| Campo | Significado |
|---|---|
| `instrument` | símbolo pedido, tipo (cfd/future/index/equity), subyacente de opciones, de barras y si es **proxy** |
| `options_underlying`, `options_fallback_used` | cadena realmente usada; `true` si el índice no tenía datos y se usó el ETF |
| `spot`, `spot_source`, `spot_estimated` | `aggregates` = precio negociado; `options_parity`/`options_max_oi` = **estimado** |
| `chain` | contratos, vencimientos, cobertura de IV y OI, % de IV rellenada |
| `bars_symbol`, `bars_source`, `bars_session`, `bars_last_ts` | barras usadas, fuente, sesión y hora de la última barra (hora NY) |
| `estimated` | qué partes son estimaciones y con qué método |
| `warnings` | avisos (proxy, datos desactualizados, duplicados, respaldo gratuito…) |
| `strike_bucket` | ancho del tramo si se agruparon strikes |
| `generated_at`, `cache_age_s`, `timezone`, `status` | hora de cálculo (UTC), edad en caché, zona del mercado, `ok`/`degraded` |

## Instrumentos

| Pedido | Opciones | Barras / volumen | Nota |
|---|---|---|---|
| SPX500 / US500 | SPX (si falla → SPY) | SPY | proxy |
| NAS100 / US100 | NDX (si falla → QQQ) | QQQ | proxy |
| US30 | DIA | DIA | DJX casi no tiene liquidez |
| XAUUSD | GLD | GLD | el oro al contado no tiene opciones |
| WTI / USOIL | USO | USO | escala de precio distinta al barril |
| Futuros (ES, NQ, YM, CL, GC…) | índice/ETF asociado | ETF | proxy |
| Índices (SPX, NDX, RUT…) | el índice | su ETF | los índices no tienen volumen |

## Cadena de opciones

- Solo vencimientos **≥ hoy** (hora de Nueva York), ordenados por vencimiento.
- Strikes dentro de **±12 % del spot** (±20 % por defecto en Net Drift, configurable 5–30 %).
- Se completan exactamente `max_expiries` vencimientos (el siguiente, incompleto, se descarta).
- IV absurda (≤ 1 % o > 500 %) se descarta; los huecos se rellenan con la **mediana del mismo vencimiento**. Sin ninguna IV real la cadena se rechaza (antes se usaba un 22 % fijo).
- **Tiempo (desde 2026-12, `profitlab/timeutil.py`, una sola convención para griegas, IV y paridad):**
  - Un vencimiento expira a las **16:00 hora de Nueva York** de su fecha (PM-settled; SPXW/NDXP diarias).
  - `T` (años) = (cierre del vencimiento − ahora) / 365 días naturales, con un mínimo de **1 hora** (`PROFITLAB_MIN_T_HOURS`) para que Γ ∝ 1/√T no diverja en los últimos minutos.
  - `dte` = fecha del vencimiento − fecha de **hoy en Nueva York** (antes: fecha UTC → de 20:00 a 24:00 ET el vencimiento de hoy y el de mañana salían ambos con dte 0).
  - Los vencimientos cuyo cierre ya pasó se **excluyen** (antes el 0DTE vencido seguía tras las 16:00 con T = 1 día). Se declara en `meta.warnings`.
  - Antes: `T = max(días desde la medianoche UTC, 1)/365` → un 0DTE a las 10:00 se valoraba con un día entero.
- `r = 4,5 %` y `q = 0`.
- **Multiplicador:** `mult` = acciones por contrato que da el proveedor (`shares_per_contract`; contratos ajustados por splits). 100 si no viene.

## Modo pro con 15 min de retraso (plan actual: Options Starter + Basic)

Todo el motor trabaja con los datos que da el plan actual, sin contratar nada más, y declara el retraso en `meta.data_delay_min` (15).

**Volatilidad implícita desde el precio.** Cuando Massive no trae la IV de un contrato, se calcula invirtiendo Black-Scholes sobre su precio real (mid bid/ask; si no hay, el último). Se usa bisección de 80 iteraciones entre 1 % y 500 %, con el mismo `T`, `r` y `q` que las griegas. Si el precio no es coherente (≤ valor intrínseco descontado o ≥ cota superior), no se fuerza: queda la mediana del vencimiento o NaN. `meta.chain.iv_sources` indica el % de IV del proveedor, calculada (`quotes`), por mediana o sin dato.

**Precio del subyacente (orden de calidad):**
1. barra de 1 min de hoy (agregados) — precio negociado;
2. subyacente del snapshot de opciones;
3. paridad put-call con las cotizaciones de opciones (estimado, mismo retraso que la cadena). Si el spot inicial es burdo (strike con más OI o cierre de ayer), se refina por paridad con la propia cadena cargada (strikes ±4 % de los 2 primeros vencimientos, mediana de `C − P + K·e^(−rT)`) antes de calcular la IV y las griegas (`options_parity_chain`);
4. cierre de ayer (planes Basic) — estimado y viejo;
5. strike con más open interest — estimación burda.

Antes, el cierre de ayer se marcaba como "precio negociado".

**Barras intradía.**
- **Caché compartida:** una descarga por (símbolo, intervalo, periodo) cada 60 s (`PROFITLAB_BARS_TTL`), para todas las vistas y usuarios, con un solo hilo descargando.
- **Fuente más reciente:** se usa la primera fuente que tenga la sesión esperada. Si Massive (Basic) solo trae hasta ayer, se pasa a Yahoo.
- **Último dato bueno:** si todas las fuentes fallan, se sirve el último válido con aviso.
- **Cortocircuito:** si el plan no da la barra de hoy, Massive no se vuelve a consultar en 10 minutos (`PROFITLAB_INTRADAY_COOLDOWN`), para no frenar las respuestas con los reintentos del límite de 5 llamadas/min.

**Diagnóstico público:** `GET /api/health?probe=SPX500` indica el subyacente usado, el motivo del sustituto, el origen del spot, las fuentes de IV y las barras (fuente, sesión y errores). No incluye datos de usuarios.

## GEX / DEX (Gamma & Flow, Espectro 2D/3D, GEX Heatmap)

El open interest **no dice quién está largo o corto**: cualquier signo "de dealer" es un **supuesto**, y se declara.

```
GEX_contrato = s × gamma_BS × OI × mult × spot² × 0,01     s = +1 call, −1 put        [USD por 1 % de movimiento]
DEX_contrato = s × delta_BS × OI × mult × spot                                        [USD de delta]
   convention = oi_net (DEFECTO): s = +1 → delta neta del OI (calls > 0, puts < 0); sin supuesto de dealer
   convention = dealer          : s = +1 call, −1 put → supuesto de dealers largos calls / cortos puts
```

- **GEX:** supuesto clásico (dealers largos en calls, cortos en puts). Es una estimación de la cobertura, no una posición observada.
- **DEX `oi_net`** (por defecto): no presupone nada y **cambia de signo por strike** según el balance call/put del OI. Es lo que muestran por defecto Delta Surface, el Espectro en modo DEX, Gamma & Flow y Niveles (Δ Wall = mayor DEX positivo; Δ− mayor = mayor DEX negativo).
- **DEX `dealer`**: mismo supuesto que el GEX. Con un signo fijo por tipo resulta **≥ 0 por construcción** (dealers largos de delta → cubren vendiendo subyacente); lo informativo es la magnitud por strike/vencimiento. Se marca en `meta.estimated.dex_dealer_sign`.
- **Error corregido (2026-12):** antes el DEX usaba `s = −1 call, +1 put` — el supuesto *contrario* al del GEX — y con Δcall > 0 y Δput < 0 cada contrato aportaba DEX ≤ 0. La superficie entera era de un solo signo: Delta Surface se veía igual en todos los activos y `delta_flip`/`delta_wall` caían en su valor de reserva.
- La convención usada viaja en `meta.dex_convention` y `meta.dex_convention_desc`; `?convention=oi_net|dealer` en `/api/gex_heatmap` y `/api/delta_surface`.

Se suman por strike o por (strike, vencimiento). Las celdas sin contratos son `null` (huecos), no 0. La app dibuja las superficies en **USD reales** (escala lineal o logarítmica con signo, ambas con eje etiquetado en USD); ya no se comprime la altura con `tanh`.

## Delta Surface (reemplazada en esta versión)

**Antes:** delta teórico de una opción hipotética ATM sobre una rejilla de precio ±15 % × 1–60 días con una sola IV. Como el delta solo depende de spot/strike y σ√T, la superficie era casi idéntica en todos los activos y no usaba open interest.

**Ahora:** exposición delta construida con el OI real, `DEX` por **strike × vencimiento** (4/8/12 vencimientos, ±12/24/40 pasos de strike), con la convención del apartado anterior. La respuesta trae las tres matrices (`z_net`, `z_call`, `z_put`; neto = calls + puts) y sus totales, para cambiar de vista y comparar calls/puts sin otra descarga. Sin open interest no se calcula.

**Pendiente (no se simula):** histórico de la superficie y comparación temporal — requieren guardar snapshots de la cadena (Entregable 6).

## Agrupación de strikes

Si la ventana tiene más de 40 strikes, se agrupan en tramos "redondos" (paso base × 1, 2, 2,5, 5, 10…) y se **suma** la exposición del tramo. Conserva el total exacto y evita el patrón en dientes de sierra de índices como SPX, donde el open interest se concentra en strikes redondos.

## Volume Profile (v2, Entregable 3 — `profitlab/volume_profile.py`)

Estimación desde velas OHLCV (declarada en `meta.estimated.volume_by_price`). El proveedor no entrega el volumen negociado en cada precio.

**Rejilla.** `bins` filas iguales entre el mínimo y el máximo del rango, o filas de `row_size` (precio) ancladas a múltiplos de ese tamaño (máx. 400 filas).

**Reparto del volumen de cada vela (`method`):**
- `range` (defecto): proporcional al **solape** del rango [low, high] con cada fila. Antes se repartía a partes iguales entre las filas tocadas, de modo que una vela que apenas rozaba una fila le daba lo mismo que a las que cubría enteras.
- `close`: todo el volumen al cierre.
- `hlc3`: todo el volumen al precio típico (H + L + C) / 3.
- Vela sin rango (high = low): todo a su fila.

**Niveles.**
- **POC:** fila con más volumen. En empate, la más cercana al centro del rango (antes, la más baja).
- **Value Area (70 % por defecto, en pasos de 5 %):** desde el POC se añade la fila vecina con más volumen (empate → arriba) hasta alcanzar la fracción. VAH y VAL son sus bordes.
- **HVN:** máximo local del perfil suavizado (media de 3 filas) con volumen ≥ 1,25 × la media.
- **LVN:** mínimo local con volumen ≤ 0,5 × la media, solo entre zonas con volumen.
- **POC / VAH / VAL en desarrollo** (`developing`): tras cada vela, los niveles del perfil **acumulado hasta esa vela**, sin volumen futuro. Se reinician en cada sesión. La rejilla es la del rango completo, para que sean comparables.
- **Perfil de cada sesión** (`profiles`): POC, VAH y VAL finales de cada día, sobre la misma rejilla que el compuesto. La suma de los volúmenes de las sesiones es igual al volumen del compuesto.

**Rango.** `sessions` = 1 (sesión), 5 (semana), 10, 20 (mes) o N (hasta 30). Con 1 sesión se usan velas de 1 minuto; con varias, de 5 minutos. Si el proveedor entrega menos sesiones de las pedidas, se avisa (`sessions_found`). Se usa la sesión regular **09:30–16:00 de Nueva York**. Índices y CFD usan el volumen de su ETF. Sin volumen → error, nunca un perfil vacío.

**Equivalente en el instrumento del trader (decisión D3, `cfd`).** Para CFD, futuros e índices, el nivel del proxy se traduce así: `equivalente = nivel × (referencia / proxy)`, con los dos precios tomados en el **último minuto común**.
- Referencias: ^GSPC, ^NDX, ^DJI, ^RUT; futuro del mes para el oro (GC=F) y el petróleo (CL=F), porque el contado no tiene cotización pública fiable; `<FUT>=F` para los futuros.
- Es una **estimación** (`meta.estimated.cfd_equivalent`): no incluye la base entre el CFD de cada bróker y la referencia pública.
- Si el proxy ya cotiza en la escala del trader (razón ≈ 1), no se muestra.

## Volatility Drift (v2, Entregable 3 — `profitlab/realized_vol.py`)

```
r_t        = ln(C_t / C_{t−1}) DENTRO de la sesión regular; el primer retorno de cada sesión (hueco nocturno) se descarta
RV_w(t)    = desv_muestral(últimos w retornos válidos) × √(252 × 390) × 100      [% anual], w = 10, 20 y 60 min
HV_n       = desv_muestral(ln C_d/C_{d−1}, últimas n sesiones) × √252 × 100      n = 10, 20, 60, 252
Parkinson  = √( Σ ln(H_d/L_d)² / (4·ln2·n) ) × √252 × 100                      n = 20
z intradía = (RV_hoy(09:30→ahora) − media) / desv  de la RV de las sesiones anteriores en la MISMA franja (velas 5 min, ~20 sesiones)
z HV20     = (HV20 hoy − media) / desv de la HV20 del último año
IV         = IV ATM del primer vencimiento (%); sin IV real, null
```

- **Sin mínimo de velas de hoy.** La ventana puede empezar en la sesión anterior (excluyendo el hueco). Hay lectura desde la primera vela del día; la app sombrea ese tramo (`warmup_points`). Antes hacían falta w + 2 velas de hoy: el indicador fallaba los primeros ~21 minutos.
  - En la vela del hueco no hay retorno nuevo: se muestra la ventana que termina en el cierre anterior.
  - Sin sesión anterior disponible, las primeras lecturas usan al menos 5 retornos y se avisa.
- **Estados.**
  - Intradía: z ≥ +1 → expansión; z ≤ −1 → contracción; si no, normal.
  - Estructura: HV10 / HV60 ≥ 1,25 → expansión; ≤ 0,80 → contracción.
  - Con menos de 5 sesiones comparables no hay z: se avisa, no se inventa.
- **Fórmula conservada** para la RV de 20 min (dirección del drift, `ARV − IV`). La única diferencia: el retorno del hueco nocturno ya no entra en la ventana.
- **VIX** no tiene ETF con volumen. Se mide la volatilidad realizada del propio índice ("vol de la vol"), con aviso. Antes fallaba siempre.
- La vela diaria de hoy se excluye de la HV mientras la sesión no ha cerrado.

## Net Drift (v2, Entregable 3 — `profitlab/premium_drift.py`)

**Definición formal**
```
precio_i  = VWAP del día del contrato (exacto) → si no, mid de la última cotización (bid, ask > 0 y ask ≥ bid) → si no, último  (aprox.)
prima_i   = volumen_día_i × precio_i × multiplicador_i                                  [USD]
Calls = Σ prima_i (calls)   Puts = Σ prima_i (puts)   Neto = Calls − Puts
```

- **Prima negociada, no comprada.** Sin el lado agresor de cada operación no se puede saber si fue compra o venta. Un neto positivo indica más prima negociada en calls, no "dinero alcista".
- **Ámbito acotado y declarado** (`scope`): 8 vencimientos y strikes ±20 % por defecto (`exp` ≤ 12, `strike_pct` 5–30 %). Antes eran 12 vencimientos ±25 % (cadena muy pesada).
- **Origen del precio** declarado en `meta.price_source_share`. Si parte se valora con mid o último, se marca `meta.estimated.premium_price`. Los contratos sin ningún precio no suman, y se avisa.
- **Curva intradía estimada** (`meta.estimated.curve`; el proveedor no da operaciones de opciones con hora):
  ```
  r_t = C_t − C_{t−1} (r_0 = 0) · σ = desv(r) · u_t = ½ + ½·tanh(r_t / (1,2σ))
  w_call(t) = V_t·u_t / Σ V·u    w_put(t) = V_t·(1 − u_t) / Σ V·(1 − u)
  Call(t) = Calls · Σ_{s≤t} w_call(s)    Put(t) = −Puts · Σ_{s≤t} w_put(s)
  ```
  Propiedades verificadas en las pruebas: es acumulada, termina exactamente en el total real y con precio plano reparte solo por volumen.
- **Muestras observadas** (`observed`): cada recálculo (≈ 30 s mientras alguien mira) guarda el total real del proveedor con su hora (consulta − retraso del proveedor). Es la única parte de la curva que no es un modelo. Vive en memoria: se reinicia si el servidor se reinicia.
- **Sin prima negociada** (premercado, fin de semana, primeros minutos con el retraso de 15 min o feriado): respuesta **200** con `state = "no_volume"`, el motivo y el precio. Antes devolvía un error 502. Sin velas del subyacente: `state = "no_bars"` con los totales reales.

## Options Analytics (Entregable 6 — `profitlab/options_analytics.py`, `profitlab/snapshots.py`)

**Griegas por contrato** (Black-Scholes-Merton con la IV de cada contrato, T hasta las 16:00 NY del vencimiento, r = 4,5 %, q = 0). Validadas contra **QuantLib 1.44** (`tests/fixtures/quantlib_greeks.json`; Vanna y Charm por diferencias centrales del delta de QuantLib, Charm con extrapolación de Richardson): error relativo ≤ 1e-5 en Δ, Γ, ν, Θ, ρ y Vanna, ≤ 6e-4 en Charm y ≤ 1,1e-4 en el precio (aproximación de `erf`). También se comprueba el ejemplo de Hull (S=49, K=50, σ=20 %, T=20 semanas).

**Exposición** (USD, por strike × vencimiento, calls y puts por separado):
```
Δ     = s·Δ·OI·mult·S                 USD equivalentes en subyacente
Γ     = s·Γ·OI·mult·S²·1 %            USD de delta por 1 % de movimiento  (= GEX con s de dealer)
Θ     = s·Θ_año/365·OI·mult           USD por día natural
ν     = s·ν/100·OI·mult               USD por 1 punto de volatilidad
ρ     = s·ρ/100·OI·mult               USD por 1 punto porcentual de tipo
Vanna = s·(∂Δ/∂σ)/100·OI·mult·S       USD de delta por 1 punto de volatilidad
Charm = s·(∂Δ/∂t)/365·OI·mult·S       USD de delta por día natural
```
`s` = +1 en todos los contratos con la convención **oi_net** (la griega del open interest con su propio signo, sin supuesto) o +1 calls / −1 puts con **dealer** (supuesto declarado en `meta.estimated`). Antes `vanna_by_strike`/`charm_by_strike` usaban el signo opuesto al GEX: corregido, ahora siguen la convención de `dex_convention`. Una put muy dentro del dinero puede tener Θ > 0 con r > 0: es correcto. Los totales son de toda la cadena pedida; la rejilla, de la ventana de strikes.

**Smile** (por vencimiento):
- Forward por paridad con la propia cadena: `F = K + e^{rT}(C − P)`, mediana de los strikes a ±5 % del spot con mid bid/ask de call y put (≥ 3 pares, |F/S − 1| < 10 %). Sin cotizaciones (el plan Options Starter suele no traer bid/ask) → `F = S·e^{(r−q)T}` declarado en `meta.estimated.forward`.
- Puntos: solo **fuera del dinero** respecto a F (puts K < F, calls K ≥ F) y solo con **IV real** (`iv_source` = proveedor o calculada desde el precio). Los contratos con IV imputada por la mediana del vencimiento y los de bid = 0 se excluyen: dibujarían un smile plano que no existe.
- `atm_iv` = IV interpolada linealmente en `k = ln(K/F) = 0`. `iv_p25`/`iv_c25` = IV en Δput = −0,25 / Δcall = +0,25 (delta BSM con la IV de cada punto, interpolación lineal en delta). `RR25 = iv_c25 − iv_p25` (< 0 = puts más caras), `BF25 = (iv_c25 + iv_p25)/2 − atm_iv`. Ídem 10Δ. **Sin extrapolar**: si no hay puntos reales a ambos lados del objetivo → `null`.

**Estructura temporal**: ATM, RR y BF por vencimiento (dte desde HOY en NY; antes `/api/vol_drift` lo medía desde el primer vencimiento) y volatilidad forward `σ_fwd = √((σ₂²T₂ − σ₁²T₁)/(T₂ − T₁))`. Varianza forward negativa = arbitraje de calendario en las cotizaciones → `null` y `calendar_arb: true` (se avisa, no se corrige).

**Vencimiento constante** (7 y 30 días, para comparar en el tiempo aunque los vencimientos cambien): ATM interpolada en varianza total (σ²T lineal en T); RR25/BF25 lineales en T. Fuera del rango de vencimientos → `null`.

**Snapshots históricos**: el proveedor solo da la cadena de ahora; para comparar con días anteriores se **guarda** una foto compacta (smile de 8 vencimientos, métricas a 7/30 días, totales de griegas) como mucho una vez cada `PROFITLAB_SNAPSHOT_MIN_GAP_MIN` (30) minutos por activo con el mercado abierto (lun–vie 09:30–16:15 NY). Se guarda al abrir la vista o, con `PROFITLAB_SNAPSHOT_TICKERS`, desde un hilo del servidor aunque nadie mire. La comparación (`ref` = 1d/1w/1m) usa el snapshot guardado más reciente anterior a esa fecha; si no existe, lo dice (`found: false`). **Nunca se reconstruye el pasado con un modelo.** Almacén: `PROFITLAB_SNAPSHOT_DB` = `sqlite:///ruta` (por defecto `data/options_snapshots.db`) o `mysql://…` (PyMySQL); `off` lo desactiva.

## Order Flow (Entregable 7 — `profitlab/orderflow.py`, versión gratuita ESTIMADA)

Velas reales de 1 min del subyacente con volumen (Yahoo, gratis; CFD → su ETF). Ninguna fuente gratuita da cada operación con su lado, así que el reparto se **estima** con Bulk Volume Classification (Easley, López de Prado y O'Hara, 2012): `compra = V·Φ(ΔC/σ_ΔC)`, `venta = V − compra`, con σ de las 60 velas ANTERIORES (sin mirar al futuro; arranca con la sesión previa; sin σ suficiente → 50/50 declarado). CVD = Σ delta desde las 09:30 NY. Footprint: el volumen estimado de cada vela se reparte entre las filas de su rango (como el Volume Profile «rango») por tramos de 5/15/30 min. Imbalance estimado: fila con compra ≥ 3× venta (o al revés) y ≥ 0,2 % del volumen; apilado = ≥ 3 filas seguidas. No es el imbalance diagonal bid/ask de un footprint real. Divergencia: precio y CVD en direcciones opuestas en las últimas 30 velas (descriptivo). Todo se marca `meta.estimated.order_flow`.

## Quant Analytics Engine (Entregable 8 — `profitlab/quant_engine.py`)

Cierres diarios reales del precio que ve el trader (referencia D3, p. ej. ^NDX; si no, el subyacente). Rendimientos log para estadística (media, vol ×√252, asimetría y curtosis con momentos sesgados, Jarque-Bera `n/6·(S² + K²/4)` ~ χ²₂, ACF y Ljung-Box `n(n+2)Σρ²/(n−k)` ~ χ²₁₀, VaR/CVaR históricos); simples para rendimiento (CAGR por días naturales, Sharpe y Sortino con rf = 0 y desviación a la baja respecto a 0, Calmar = CAGR/|máx. DD|) y beta/correlación de 63 sesiones. Regímenes sin mirar al futuro: volatilidad por percentil de la HV20 en el último año (terciles) y tendencia por cierre vs SMA200 y pendiente de la SMA50 a 20 sesiones; rendimiento futuro a 5/20 sesiones condicionado al régimen con `n_indep = n/h` (ventanas solapadas). χ² sin scipy (gamma incompleta regularizada). Validado contra scipy 1.18 / statsmodels 0.15 con error ≤ 1e-9.

## Frescura y validación

- Barras duplicadas o con high < low se descartan (con aviso).
- Con el mercado abierto, una última barra con más de 20 minutos marca "datos desactualizados".
- Mercado abierto sin barras de hoy: se avisa que se muestra la sesión anterior.
- **Caché en memoria acotada** (`PROFITLAB_CACHE_MAX`, 1500 entradas): primero se purga lo caducado y después lo más antiguo; `value_area` se redondea a pasos de 5 % en la clave (auditoría E1, riesgo MEDIO de agotar memoria).
- El proveedor `demo` (datos simulados) y el modo `PROFITLAB_DEMO` (sin control de acceso) están **bloqueados en producción** (`RENDER` o `PROFITLAB_ENV=production`).

## Pruebas

`tests/test_motor_auditoria.py` (26 pruebas con datos fijos y reproducibles): instrumentos, zona horaria, filtros de la cadena, IV sin constantes, sesión, aislamiento entre activos y caché, cálculo manual de una celda DEX, linealidad en el OI, Volume Profile, HVN/LVN, Volatility Drift contra la fórmula, Net Drift contra los totales y agrupación de strikes. `tests/test_entregable2.py` (espectro y Delta Surface) y `tests/test_entregable3.py` (23 pruebas: reparto proporcional, métodos, rejilla anclada, POC en desarrollo sin mirar al futuro, perfiles por sesión, equivalente CFD, caché acotada, retornos sin hueco nocturno, RV desde la primera vela, z-score en la misma franja, HV y Parkinson, VIX, VWAP y multiplicador en la prima, curva estimada, estados sin volumen y muestras observadas). `tests/test_entregable6.py` (griegas contra QuantLib y Hull, unidades y convención de las exposiciones, forward por paridad, smile sin IV imputada ni extrapolación, vol forward, vencimiento constante, snapshots y comparación solo con lo guardado). Ejecutar con `pytest -q`.

## Cambios 2026.12.11-f2 (Fase 2 de la auditoría)

- **Fecha de mercado en Nueva York para la cadena vieja.** `dataquality` comparaba los vencimientos con la fecha UTC: de 19:00 a 24:00 (NY) daba por expirados los de hoy y rechazaba la cadena. Ahora usa `timeutil.today_ny(timeutil.now_utc())`, el mismo reloj que el resto del motor.
- **Cadena cortada por el tope de contratos** (`POLYGON_MAX_STRIKES`). Si la paginación se detiene por el tope, el último vencimiento recibido llegó a medias: se descarta (o, si es el único, se conserva marcado) y `meta.warnings` lo dice. Antes se usaba como completo y sesgaba GEX/DEX (SPX con muchos vencimientos).
- **Proxies sin «con avisos» permanente.** La nota «NAS100 se calcula con QQQ» va a `meta.notices` (informativa) en vez de `meta.warnings`; `status` solo pasa a `degraded` por problemas reales del dato.
- **Gamma flip declarado como estimación** en `meta.estimated.gamma_flip`, con el método que lo produjo (neto en ±10%, por strike o neto en todo el rango). Es una interpolación con el spot actual, no un «zero gamma» re-valorado.

