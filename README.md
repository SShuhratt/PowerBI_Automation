# AutoBI Studio — Self-Healing Spreadsheet, SQL & Telegram to Power BI Engine

AutoBI Studio is a deterministic data-engineering and analytics platform that transforms messy spreadsheets, live Google Sheets, 1C exports, CRM funnels, and read-only SQL queries into audited executive dashboards, **Telegram Mini App** briefings, and import-ready Microsoft **Power BI (`.pbip`)** projects.

Available via the **Web Studio & Landing Portal (`/` & `/studio`)**, native **Telegram Mini App (`/tg-app` + `@auto_bibot`)**, and **CLI / Desktop Pipeline (`run_pipeline.py`)**.

---

## Key Capabilities

* **Multi-Domain & Universal Custom Schema Classification (`domain_classifier.py`, `regional_presets.py`):**
  * Auto-scores spreadsheets across **5 core domains**:
    * **🛍️ Sales & E-Commerce:** Orders, Revenue, Units Sold, Unit Price, AOV, Cancellation Rates.
    * **📣 Marketing & Paid Media:** Spend, Impressions, Clicks, Conversions, CTR, CPC, ROAS.
    * **👥 HR & People Operations:** Headcount, Active vs. Terminated Staff, Attrition Rate, Payroll, Salary.
    * **📦 Inventory & Supply Chain:** Stock Valuation, SKUs, Stockout Rate, Reorder Thresholds, Lead Time.
    * **💳 Finance & Accounting:** Revenue, OPEX, Net Income, Operating Margins, Budget Variance.
  * **Custom / Universal Schema Engine:** Works on arbitrary columns with original human-readable `display_labels` (no raw `snake_case` boilerplate) and smart trend/category chart generation.
  * **Regional CRM & Marketplace Export Presets (`regional_presets.py`):** Zero-API enrichment for **amoCRM / Bitrix24** deal exports, **Uzum Market** seller commission/payout exports, and **Payme / Click** merchant statements.

* **Self-Healing ETL, CFO Anomaly Firewall & Enrichment (`cleaner.py`, `cbu_client.py`):**
  * Detects offset header banners, strips human-added `Total` / `Subtotal` / `Итого` trailer rows, normalizes European/CIS decimal formats and CP1251 Cyrillic CSVs, and unpivots **1C / ERP monthly cross-tab matrices**.
  * Reconstructs missing domain metrics (`Revenue`, `CTR`, `CPC`, `Stock Value`, `Net Income`, `Net Payout`).
  * **CFO Red-Flag Engine:** Flags duplicate rows, duplicate invoices/transactions, negative margins/profit, zero-price deliveries, and $>3\sigma$ outliers (`Audit_Exceptions` table in `.pbip`).
  * **Live `CBU.uz` FX & Pareto `80/20`:** Converts mixed currencies via Central Bank of Uzbekistan official exchange rates (`UZS`/`USD` dual reporting + `Currency_Selector` table) and tags Class `A/B/C` drivers.

* **Native Power BI Project & DAX Studio (`pbi_model.py`, `pbip_generator.py`):**
  * Builds production `DAX` measures (`YTD`/`YoY` time intelligence, FX switcher, Pareto Class A share) and Power Query (`M`) `LoadData.m` scripts (supporting local CSVs and live Google Sheets `Web.Contents()`).
  * Exports downloadable Starter Kit `.zip` bundles containing `cleaned_data.csv`, `LoadData.m`, `dax_measures.dax`, `POWER_BI_MEASURES_CHEATSHEET.md`, `audit_log.json`, standalone `Executive_Dashboard_Preview.html` (`dashboard_preview.py`), and a native **`.pbip` + `model.bim` (`Dim_Date` star schema)** bundle.

* **Interactive BI, Saved Reports & Automated Digests (`web_app.py`, `reports_store.py`, `scheduler_service.py`):**
  * **3D Animated Landing Page (`/`):** Dual Dark/Light theme, `EN / RU / UZ` localization, zero-login **Live Sample Sandbox** (`/api/public-demo/<domain>`), and transparent pricing (`Starter $0` / `Pro $19` / `Business $59`).
  * **Interactive Chart Builder & Top-Bar Slicers:** Dynamic `POST /api/session/<id>/query` filtering across categories/date ranges plus per-chart Type (`Bar`/`Line`/`Doughnut`), Dimension, Metric, and Aggregation (`Sum`/`Avg`/`Count`/`Max`) overrides.
  * **Encrypted "My Reports" Gallery (`reports_store.py`):** Opt-in persistent report storage (`SQLite WAL` + `AES-256-GCM`) with snapshot history and automated **MoM / period-over-period KPI delta** badges.
  * **Read-Only PostgreSQL & MySQL Connector (`sql_connector.py`):** SSRF-hardened URI check, `SELECT`/`WITH`-only enforcement, `READ ONLY` transactions, credential masking, 10s statement timeout, and 50,000-row cap.
  * **Scheduled Telegram Digests (`scheduler_service.py`):** Multi-worker lease-locked `daily` and `weekly_mon` recurring Telegram executive briefings with optional anomaly-only alerting.

* **Telegram Mini App & Interactive Bot (`telegram_client.py`, `/tg-app`, `/api/telegram/webhook`):**
  * **`HMAC-SHA256` `initData` Auto-Auth:** Seamless in-Telegram launch at `/tg-app` with automatic Dark/Light theme & language sync, Telegram `BackButton`, Saved Reports browser, and authenticated `.zip` export.
  * **Interactive Chat Commands & File Uploads:** Drop any `.xlsx`, `.xls`, or `.csv` directly into `@auto_bibot` chat (or run `/start`, `/demo`, `/reports`, `/help`) to receive KPI digests, attached interactive HTML reports, and one-tap Mini App inline buttons.

* **Security & Zero-Persistence Architecture (`security_vault.py`, `session_store.py`):**
  * Default **2-hour ephemeral TTL** sessions with 1-click purge, `AES-256-GCM` encryption at rest for sessions/users/reports/schedules, `HMAC-SHA256` blind email indexing, salted `scrypt` password hashing, HMAC-signed HTTP-only cookies + `X-AutoBI-Token`, CSV formula/DDE injection neutralization, IP login rate-limiting, and strict CSP headers.

---

## Quickstart

### 1. Requirements
* Python 3.10+
* Install dependencies:
  ```bash
  pip install -r requirements.txt
  ```

### 2. Running the Web Portal
```bash
python web_app.py --port 5000
```
* Landing Page: [http://127.0.0.1:5000/](http://127.0.0.1:5000/)
* Studio Workspace: [http://127.0.0.1:5000/studio](http://127.0.0.1:5000/studio)
* Telegram Mini App: [http://127.0.0.1:5000/tg-app](http://127.0.0.1:5000/tg-app)

### 3. Running via CLI
```bash
python run_pipeline.py --input "path/to/your/spreadsheet.xlsx" --launch-pbi
```

### 4. Running the Test Suites
```bash
# Multi-domain classification & DAX modeling
python test_domain_classifier.py

# Exhaustive spreadsheet healing & edge cases
python test_edge_cases.py

# Web portal, security vault, slicers, saved reports, scheduler, SQL & Telegram Mini App
python test_web_app.py
```

---

## Repository Structure

```text
power_bi_automation/
├── cleaner.py                 # Self-healing ETL, 1C unpivot, CBU FX, Pareto & CFO anomalies
├── cbu_client.py              # Central Bank of Uzbekistan live FX rates & currency normalization
├── dashboard_preview.py       # Standalone offline interactive Chart.js HTML report generator
├── domain_classifier.py       # Multi-domain & custom schema classification engine
├── google_sheets.py           # Live Google Sheets CSV ingestion & URL parser
├── i18n_translations.py       # Server-side EN/RU/UZ translations & legal documents
├── pbi_model.py               # Domain-tailored DAX & Power Query (M) generator
├── pbip_generator.py          # Native Power BI Project (.pbip) & Dim_Date model.bim builder
├── regional_presets.py        # amoCRM/Bitrix24, Uzum Market & Payme/Click export presets
├── reports_store.py           # AES-256-GCM encrypted Saved Reports gallery & MoM KPI deltas
├── run_pipeline.py            # CLI orchestrator & Power BI Desktop launcher
├── scheduler_service.py       # Lease-locked automated digest scheduler (daily / weekly_mon)
├── security_vault.py          # AES-256-GCM crypto vault, HMAC blind index & scrypt auth
├── session_store.py           # Encrypted multi-worker Redis / SQLite WAL session cache
├── sql_connector.py           # Read-only PostgreSQL & MySQL connector with SSRF/SQL guards
├── telegram_client.py         # Bot API dispatcher, webhook helpers & WebApp initData HMAC auth
├── web_app.py                 # Flask portal APIs, Mini App routes, webhook & security headers
├── templates/
│   ├── landing.html           # 3D pipeline landing page, live zero-login demo & pricing
│   ├── index.html             # Studio workspace & Telegram Mini App shell
│   └── legal.html             # Localized Privacy Policy & Terms of Service (/privacy, /terms)
├── static/
│   ├── css/style.css          # Dark/Light responsive CSS system
│   ├── img/                   # Brand SVG logo, multi-size PNG favicons & manifest assets
│   └── js/
│       ├── app.js             # Studio UI, slicers, chart builder, reports gallery & TG Mini App
│       ├── i18n.js            # Dynamic EN/RU/UZ frontend translation engine
│       ├── landing3d.js       # 3D isometric pipeline canvas animations & pricing switcher
│       └── theme.js           # Dark/Light theme controller
├── test_domain_classifier.py  # Domain classifier & DAX test suite
├── test_edge_cases.py         # Spreadsheet edge cases & healing test suite
├── test_web_app.py            # Full integration & security test suite
├── Dockerfile                 # Non-root Gunicorn production container
└── requirements.txt           # Python dependencies
```
