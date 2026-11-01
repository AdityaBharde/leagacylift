# LegacyLift AI — Architecture Overview

LegacyLift AI is a conservative, governance-first migration workbench that translates a well-defined subset of Oracle SQL and selected PL/SQL reporting queries into **PySpark** (Spark SQL + DataFrame wrapper) or **BigQuery SQL**.

## Core Principles

1. **Conservative Subset**: Unsupported Oracle/PL/SQL constructs (e.g., `CONNECT BY`, `MERGE`, `MODEL`, `PIVOT`, cursors, loops, `EXECUTE IMMEDIATE`, `(+)` outer-join syntax) are explicitly flagged and never silently dropped or marked migrated.
2. **Deterministic First, AI Second**: Supported queries are converted deterministically via SQLGlot AST transformations. An LLM proposal path is only used for flagged/unsupported cases, and all AI outputs remain marked `unverified` until parity validation and human review succeed.
3. **Strict Parity Contract**: Source and target outputs are compared on schema/types, row counts, multiset row equality, NULL counts, and exact `Decimal` financial aggregates (unless an explicit `RoundingRule` is approved).
4. **Honest Execution Labeling**: Local source execution uses a DuckDB-backed Oracle-subset emulator (`is_real_oracle=False`) and is explicitly labeled as such—never misrepresented as Oracle Database Free.
5. **Governance & Auditability**: FastAPI tracks migration IDs, source/target versions, state transitions, parity evidence, AI prompt/output/assumption logs, and immutable audit events.

## Module Layout

```
legacylift/
  models.py               # Shared Pydantic contracts & state enums
  parser/                 # Day 2: SQL import, SHA-256 hashing, AST & dependency extraction, unsupported-syntax detection
  converter/              # Day 3: Deterministic Oracle -> PySpark / BigQuery SQL + mapping notes
  fixtures/               # Day 4: Synthetic financial reporting fixtures (ReconIQ-compatible) & 12+ test queries
  adapters/               # Day 4: Isolated read-only source & target execution adapters with timeouts/limits
  parity/                 # Day 5: Schema, row count, multiset, NULL count, and exact Decimal aggregate validator
  api/                    # Day 6: FastAPI governance workflow, state machine, SQLite/PostgreSQL store, audit log
  ai/                     # Day 7: LLM proposal path for flagged cases (with offline/mock mode) & unverified marking
  exports/                # Day 7: Reproducible bundle exporter (code, compatibility, changes, parity, benchmarks)
```

## Migration State Machine

`IMPORTED` -> `PARSED` -> (`CONVERTED` | `FLAGGED_UNSUPPORTED`)
- `FLAGGED_UNSUPPORTED` -> `AI_PROPOSED` (via AI proposal, marked `unverified`)
- `CONVERTED` / `AI_PROPOSED` -> `PARITY_PASSED` | `PARITY_FAILED`
- `PARITY_PASSED` -> `PENDING_REVIEW` -> `APPROVED` | `REJECTED`

Approval is **hard-blocked** if:
- Unsupported constructs with severity `error` remain unresolved,
- Parity validation has not run or failed,
- Human review has not been explicitly recorded.
