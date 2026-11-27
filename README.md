# Global Position Manager

Herramienta de análisis de cartera de inversión personal. Agrega transacciones
de múltiples fuentes (broker, RSUs, exchanges de crypto), descarga precios de
mercado y tipos de cambio, detecta splits automáticamente, compara el
rendimiento con un benchmark de referencia, calcula plusvalías fiscales (FIFO)
y muestra todo en un **dashboard web moderno** (React) además de un informe PDF.

> **v2.0** — El frontend es ahora una SPA React + Vite + TypeScript (sustituye a
> la web vanilla y al notebook original). El backend Python (FastAPI + pandas)
> se conserva íntegro. Ver [PLAN.md](PLAN.md) e
> [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) para el detalle de la migración.

---

## Estructura del proyecto

```
Global-Position/
├── backend/                 # Todo el código Python
│   ├── main.py              # CLI (5 opciones)
│   ├── server.py            # FastAPI: API /api/* + sirve frontend/dist
│   ├── sources.json         # Configuración de fuentes, benchmark, ajustes
│   ├── requirements.txt
│   ├── src/
│   │   ├── config.py        # Rutas, constantes, logger, validate_sources()
│   │   ├── api_models.py    # Contratos Pydantic de request/response
│   │   ├── schemas.py       # Contrato canónico de operaciones
│   │   ├── loaders.py       # Carga y normalización (stocks + crypto)
│   │   ├── market_data.py   # Tickers, precios con caché, tipos de cambio
│   │   ├── core.py          # Splits, valoración, TWR, benchmark, métricas
│   │   ├── tax.py           # Plusvalías fiscales FIFO
│   │   ├── cash.py          # Registro de efectivo en cuenta (processing/cash.json)
│   │   ├── target.py        # Cartera objetivo y cálculo de rebalanceo
│   │   └── reporter.py      # Informe PDF (matplotlib)
│   └── tests/               # pytest: lógica, loaders, integración, API, efectivo
│
├── frontend/                # SPA React + Vite + TypeScript + Tailwind v4
│   ├── src/
│   │   ├── api/             # client.ts, queries.ts, types.ts, schema.d.ts
│   │   ├── components/      # ui/ (shadcn), charts/, dashboard/, layout/…
│   │   ├── pages/           # Dashboard, Operations, Crypto, Tax, Objetivo, Import, Settings
│   │   └── lib/             # format.ts (es-ES), utils.ts
│   └── dist/                # Build de producción (generado, gitignored)
│
├── input/                   # CSVs nuevos a importar
├── processing/              # operaciones.csv, crypto.csv, cash.json, target, cache/, backup/
├── output/                  # PDFs e histórico (hist-inf/)
├── run.ps1                  # Lanzador (dev / build / serve / test)
├── launch-app.ps1 / .vbs    # Lanzador de escritorio (servidor oculto + Chrome en modo app)
├── create-desktop-shortcut.ps1  # Crea el acceso directo «Global Position» en el escritorio
└── docs/paridad.md          # Verificación de paridad con el notebook original
```

---

## Instalación

Requisitos: **Python 3.12+**, **Node 20+**, **pnpm** (`corepack enable` o `npm i -g pnpm`).

```powershell
# Backend
pip install -r backend/requirements.txt

# Frontend
cd frontend; pnpm install; cd ..
```

---

## Uso diario (producción)

```powershell
# 1. Construir el frontend una vez (o tras cambios de UI)
.\run.ps1 build

# 2. Arrancar el servidor: sirve API + web en http://localhost:8000
.\run.ps1 serve
```

Abre `http://localhost:8000`. Flujo típico:

```
Descargar CSV de Degiro/Binance → arrastrar a "Importar" en la web
→ "Procesar pendientes" → el Dashboard se actualiza (caché incremental de precios)
→ PDF / fiscalidad bajo demanda
```

### Páginas

| Página | Contenido |
|--------|-----------|
| **Dashboard** | KPIs (valor, capital, plusvalía, CAGR, TWR, alfa vs benchmark), evolución del portfolio, composición, correlaciones, sección crypto; botones «Actualizar precios» y «Generar PDF» |
| **Operaciones** | Tabla con orden y filtros (ticker, moneda, fechas, búsqueda); alta manual |
| **Crypto** | Movimientos, balance por moneda con valor EUR |
| **Fiscalidad** | Resumen FIFO por año fiscal y ticker, detalle de ventas, export CSV |
| **Objetivo** | Cartera objetivo por clase/activo y propuesta de rebalanceo (`/api/target`, `/api/rebalance`) |
| **Importar** | Upload drag & drop, archivos pendientes/fuente, procesar |
| **Ajustes** | Editor de `sources.json` (fuentes, benchmark, ajustes precio/FX, JSON raw) |

### Efectivo y cartera objetivo

- **Efectivo:** el efectivo en cuenta se registra vía `/api/cash` (GET/POST),
  lógica en `backend/src/cash.py`, persistido en `processing/cash.json`. Se
  muestra en el desglose por clase del Dashboard y se edita desde ahí.
- **Objetivo / rebalanceo:** la cartera objetivo se define con `/api/target`
  (GET/POST, lógica en `backend/src/target.py`) y `/api/rebalance` calcula las
  compras/ventas necesarias para acercar la cartera actual al objetivo. Se
  gestiona desde la página **Objetivo**.

### Lanzador de escritorio (Windows)

```powershell
.\create-desktop-shortcut.ps1   # crea «Global Position.lnk» en el escritorio (una vez)
.\launch-app.ps1                # arranca el servidor si hace falta y abre Chrome en modo app
.\launch-app.ps1 -Stop          # para el servidor lanzado por el lanzador (por PID)
```

El acceso directo apunta a `launch-app.vbs` (wscript, sin parpadeo de consola),
que ejecuta `launch-app.ps1` oculto. Éste reconstruye el frontend si hay código
más nuevo que el build, comprueba `/api/health`, guarda el PID en
`processing/server.pid` y la salida en `processing/server.log` /
`processing/server.err.log`.

### Seguridad

La API **solo escucha en `127.0.0.1`** (no es accesible desde la red local) y no
tiene autenticación: no la expongas a otras interfaces ni a Internet. Los datos
personales (`input/`, `processing/`, `output/`) están en `.gitignore`.

### CLI (equivalente, sin navegador)

```powershell
$env:PYTHONIOENCODING='utf-8'; python backend/main.py
```

| Opción | Acción |
|--------|--------|
| 1 | Run Analysis → pipeline completo + PDF |
| 2 | Procesar transacciones de acciones de `input/` |
| 3 | Procesar exportaciones de crypto de `input/` |
| 4 | Tax Report – Plusvalías FIFO |
| 5 | Salir |

---

## Desarrollo

```powershell
.\run.ps1 dev
```

Levanta el backend (uvicorn con reload en `:8000`) y el frontend (Vite en
`:5173`, con proxy `/api → :8000`). Edita en `frontend/src` con hot-reload.

Tras cambiar la API (endpoints o modelos Pydantic), regenera los tipos TS:

```powershell
cd frontend; pnpm gen:api    # requiere el backend levantado
```

### Tests

```powershell
.\run.ps1 test          # pytest backend + vitest frontend
```

- Backend (pytest): lógica financiera, loaders/dedup, efectivo, integración con
  mocks de yfinance y contratos de API. No requieren red. Dependencias de test:
  `pip install -r backend/requirements-dev.txt`.
- Frontend (vitest): formateadores, KpiGrid, DataTable, CapitalDelta y otros
  componentes.

---

## Configuración de fuentes (`backend/sources.json`)

Toda la configuración de fuentes, benchmark y ajustes vive en
`backend/sources.json`, editable también desde la página **Ajustes**.

### Fuentes de acciones personalizadas (ej. RSUs/vests SAP)

```json
"stock_sources": [{
  "name": "SAP Vests",
  "enabled": true,
  "file_pattern": "sap*.csv",
  "column_map": { "Date": "date", "Quantity": "available", "Price": "strike_price" },
  "defaults": { "Product": "SAP SE", "ISIN": "DE0007164600", "Coin": "USD", "Value": 0.0, "ticker": "SAP.DE" }
}]
```

### Fuentes crypto (ej. Binance)

```json
"crypto_sources": [{
  "name": "Binance",
  "enabled": true,
  "file_pattern": "binance*.csv",
  "column_map": { "Date": "UTC_Time", "Coin": "Coin", "Quantity": "Change", "Operation": "Operation" },
  "coins": ["BTC", "ETH"],
  "exclude_coins": ["EUR", "USDT", "USDC"],
  "buy_operations": ["Transaction Buy", "Transaction Revenue", "Binance Convert", "Crypto Box"],
  "sell_operations": ["Transaction Sold", "Transaction Spend", "Binance Convert", "Withdraw", "Send"]
}]
```

`buy_operations` solo importa importes positivos (entradas); `sell_operations`
solo importes negativos (ventas, conversiones, retiradas), que restan saldo y
capital aportado al tipo del día. Una operación puede estar en ambas listas.
`exclude_coins` descarta las patas fiat/stablecoin de cada operación.

### Benchmark y ajustes

```json
"benchmark": { "ticker": "IWDA.AS", "name": "MSCI World (IWDA)" },
"price_adjustments": { "NEPTF": 1000, "PSH.L": 100 },
"fx_adjustments":    { "GBX": 100 }
```

`price_adjustments`/`fx_adjustments` dividen el precio/FX descargado (útil para
valores en milésimas o peniques). Deja `benchmark.ticker` vacío para deshabilitarlo.

---

## Cálculos financieros

| Métrica | Descripción |
|---------|-------------|
| **Rentabilidad** | `(valor − capital) / capital` |
| **CAGR** | `(valor / capital)^(1/años) − 1` |
| **TWR** | Chain-linking diario eliminando el efecto de las aportaciones; anualizado |
| **Alfa** | `TWR_anual_cartera − rendimiento_anual_benchmark` |
| **Plusvalías** | FIFO por lotes (criterio AEAT), resumen por año fiscal y ticker |

Los splits se detectan por dos vías (pares compra+venta de valor neto cero, y el
historial de yfinance) y se aplican retroactivamente a las cantidades.

### Trazabilidad

- **Backup automático** de `operaciones.csv`/`crypto.csv` en `processing/backup/`
  antes de cada escritura (retención 30 días).
- **Log de auditoría** en `processing/ingesta.log`.
- **Caché incremental** de precios/FX en `processing/cache/` (solo descarga los
  días que faltan).

---

## Nota de paridad

`docs/paridad.md` documenta la equivalencia con el notebook original. Durante la
migración se detectó y corrigió un bug de caché: `price_adjustments` (p. ej.
`PSH.L /100`) no se aplicaban cuando los precios venían de caché completa, lo que
inflaba el valor de acciones ~×100 en ese ticker. Corregido en
`market_data._apply_price_adjustments` con test de regresión; CLI y dashboard
reportan ahora las mismas cifras.
