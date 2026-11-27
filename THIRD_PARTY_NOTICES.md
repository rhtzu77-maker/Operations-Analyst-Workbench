# Third-Party Notices & Data Provenance

## 1. Synthetic Demo Datasets & Schema Conventions

- **Default demo datasets (`contoso_annotated_demo_v1` and `wwi_demo_v1`) are 100% synthetic.**
  - They are generated locally and deterministically by `app/backend/opsagent/data/demo_builder.py` using fixed random seeds (`20261126` and `20261127`) and documented teaching perturbations.
  - This repository does **not** redistribute Microsoft's `ContosoRetailDW` or `WideWorldImporters` `.bak` archives, sample data rows, or proprietary SQL scripts.
- **Schema naming provenance**:
  - Table and column naming conventions in `app/business_packs/contoso/` and `app/business_packs/wwi_demo/` follow the publicly documented Microsoft sample data warehouse schemas (*Contoso Retail Data Warehouse* and *Wide World Importers*) for familiarity and compatibility with the optional ODBC ingestion pipeline (`app/backend/opsagent/data/ingest_sqlserver.py`).
  - Users who wish to load the official Microsoft ContosoRetailDW database should obtain it directly from Microsoft's official download channels under Microsoft's terms and import it locally with `opsagent.data.ingest_sqlserver`.

## 2. Direct Third-Party Open-Source Dependencies

All direct runtime and build dependencies use permissive open-source licenses compatible with MIT distribution:

### Backend (Python)

| Package | License | Purpose |
| --- | --- | --- |
| FastAPI | MIT | Local HTTP & SSE API server |
| Uvicorn | BSD-3-Clause | ASGI server |
| Pydantic | MIT | Contract & schema validation |
| DuckDB | MIT | Embedded analytical SQL engine |
| SQLGlot | MIT | Full-AST SQL safety inspection |
| LangGraph / langgraph-checkpoint-sqlite | MIT | Stateful diagnostic execution graph & checkpoints |
| mcp (Model Context Protocol Python SDK) | MIT | MCP stdio server adapter |
| PyArrow | Apache-2.0 | Parquet I/O |
| pandas | BSD-3-Clause | DataFrame & demo snapshot generation |
| NumPy | BSD-3-Clause | Numerical utilities |
| python-dateutil | Apache-2.0 / BSD-3-Clause | Date arithmetic |
| packaging | Apache-2.0 / BSD-2-Clause | Version comparison |
| PyYAML | MIT | Business pack & metric spec configuration |
| httpx | BSD-3-Clause | HTTP client |
| openai | Apache-2.0 | Optional OpenAI-compatible LLM adapter |
| pytest (dev) | MIT | Automated test suite |

### Frontend & Exporter (Node.js)

| Package | License | Purpose |
| --- | --- | --- |
| React / React DOM | MIT | Workbench UI |
| TanStack Query (`@tanstack/react-query`) | MIT | Server-state caching & queries |
| Apache ECharts | Apache-2.0 | Interactive charts & offline HTML chart bundle |
| Lucide React | ISC | UI icons |
| PptxGenJS | MIT | Native editable PPTX chart & slide generation |
| Vite / TypeScript (dev) | MIT / Apache-2.0 | Frontend build toolchain |
