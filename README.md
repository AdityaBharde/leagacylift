# LegacyLift AI

**LegacyLift AI** is a conservative, governance-first migration workbench that translates a well-defined subset of Oracle SQL and selected PL/SQL reporting queries into **PySpark** (Spark SQL + DataFrame wrapper) or **BigQuery SQL**.

> **Important Note on Local Emulators**: Local execution adapters (DuckDB/SQLite-backed Oracle-subset emulator and local PySpark/DuckDB target emulators) are **NOT** Oracle Database Free or Google BigQuery. Passing parity on local emulators is a pre-flight gate only; production cutover requires validation against target production database engines.

## Architecture & Feature Support

- [Architecture Overview](docs/architecture.md)
- [Supported Oracle SQL Feature Matrix](docs/feature_matrix.md)

### Core Workflow
1. **Import & Parse (`legacylift/parser`)**: Computes SHA-256 `source_hash`, parses Oracle SQL via SQLGlot, extracts tables/columns/functions/CTEs, and explicitly flags unsupported constructs (`CONNECT BY`, `MERGE`, `MODEL`, `PIVOT`, `(+)` outer joins, PL/SQL procedural blocks).
2. **Deterministic Conversion (`legacylift/converter`)**: Translates supported Oracle SQL constructs (`NVL`, `NVL2`, `DECODE`, `SYSDATE`, `TRUNC`, `ADD_MONTHS`, `MONTHS_BETWEEN`, `NUMBER(p,s)`, analytics) to PySpark or BigQuery SQL with explicit mapping notes.
3. **AI Proposal Path (`legacylift/ai`)**: Invoked only for flagged/failed queries. Supports a deterministic offline mode (default when no API key is set) and optional OpenAI-compatible HTTP endpoints. Every AI proposal is strictly marked `unverified=True` until both parity validation and human review succeed.
4. **Parity Validation (`legacylift/parity`, `legacylift/adapters`, `legacylift/fixtures`)**: Executes source and target SQL on isolated read-only adapters against synthetic financial fixtures and checks schema, row counts, multiset row equality, NULL counts, and exact `Decimal` aggregates.
5. **Governance & Audit (`legacylift/api`)**: FastAPI lifecycle API backed by SQLite (default) or PostgreSQL (`LEGACYLIFT_DB_URL`). Hard-blocks approval if unsupported error constructs remain, parity has not run/failed, or human reviewer is missing.
6. **Reproducible Export (`legacylift/exports`)**: Generates `target.sql`, `compatibility_report.json`, `change_summary.md`, `parity_report.json`, and `benchmark_log.json`.

## Setup

```powershell
# Activate virtual environment
.\.venv\Scripts\Activate.ps1

# Install dependencies (if not already installed)
.\.venv\Scripts\pip.exe install -r requirements.txt
```

## Running Tests

```powershell
.\.venv\Scripts\pytest.exe -v
```

## Running the End-to-End Demo

```powershell
.\.venv\Scripts\python.exe scripts/demo.py
```

## Running the API Server

### Local (SQLite)
```powershell
.\.venv\Scripts\uvicorn.exe legacylift.api.app:app --reload --port 8000
```

### Docker Compose (PostgreSQL + FastAPI)
```powershell
docker compose up --build
```
The service exposes `http://localhost:8000` (check `GET /health` and `GET /docs`).

## Optional LLM Configuration

By default, `AIProposer` runs in **deterministic offline mode** for reproducible testing and demos. To use an OpenAI-compatible endpoint:
- `LEGACYLIFT_LLM_API_KEY` (or `OPENAI_API_KEY`)
- `LEGACYLIFT_LLM_BASE_URL` (defaults to `https://api.openai.com/v1`)
- `LEGACYLIFT_LLM_MODEL` (defaults to `gpt-4o-mini`)
