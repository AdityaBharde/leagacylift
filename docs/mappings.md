# LegacyLift AI — Oracle SQL Mapping Reference

This document describes the deterministic AST mappings applied by LegacyLift AI when migrating supported Oracle SQL reporting queries to **PySpark (Spark SQL)** and **BigQuery SQL**.

---

## 1. Date & Time Mappings

| Oracle Construct | PySpark (Spark SQL) | BigQuery SQL | Notes & Caveats |
|---|---|---|---|
| `SYSDATE` | `CURRENT_DATE()` | `CURRENT_DATE()` | Oracle `SYSDATE` includes a time-of-day component; `CURRENT_DATE()` returns a `DATE` value. |
| `TRUNC(dt, 'MM')` | `DATE_TRUNC('MM', dt)` | `DATE_TRUNC(CAST(dt AS DATE), MONTH)` | Spark takes format first and returns `TIMESTAMP`. BigQuery takes `DATE` first and an unquoted date part (`MONTH`, `DAY`, `YEAR`, `QUARTER`, `WEEK`). |
| `TRUNC(dt, 'DD')` | `DATE_TRUNC('DD', dt)` | `DATE_TRUNC(CAST(dt AS DATE), DAY)` | Truncates to start of day. |
| `TRUNC(dt, 'YYYY')` | `DATE_TRUNC('YYYY', dt)` | `DATE_TRUNC(CAST(dt AS DATE), YEAR)` | Truncates to start of year. |
| `ADD_MONTHS(d, n)` | `ADD_MONTHS(d, n)` | `DATE_ADD(CAST(d AS DATE), INTERVAL n MONTH)` | Spark supports `ADD_MONTHS` directly; BigQuery uses `DATE_ADD` with `INTERVAL ... MONTH`. |
| `MONTHS_BETWEEN(d1, d2)` | `MONTHS_BETWEEN(d1, d2)` | `DATE_DIFF(CAST(d1 AS DATE), CAST(d2 AS DATE), MONTH)` | **Caveat:** Oracle & Spark return fractional months; BigQuery `DATE_DIFF` returns integer month boundaries. |
| `FROM DUAL` | *(omitted)* | *(omitted)* | Oracle's single-row dummy table `DUAL` is removed in `SELECT` statements without joins. |

---

## 2. NULL Handling & Empty String (`''`) Caveat

> **Critical Oracle Caveat:** Oracle treats an empty string `''` as `NULL` in `VARCHAR2` expressions and comparisons (`'' IS NULL` is true in Oracle). Both **PySpark** and **BigQuery** distinguish `''` (empty string) from `NULL` (`'' IS NOT NULL`). Parity validation explicitly checks NULL counts to catch discrepancies caused by empty strings in source data.

| Oracle Construct | PySpark (Spark SQL) | BigQuery SQL | Notes |
|---|---|---|---|
| `NVL(a, b)` | `COALESCE(a, b)` | `COALESCE(a, b)` | Equivalent when `a` is `NULL`; differs if `a` is `''` (empty string). |
| `NVL2(a, b, c)` | `CASE WHEN NOT a IS NULL THEN b ELSE c END` | `CASE WHEN NOT a IS NULL THEN b ELSE c END` | Expanded to explicit `IS NULL` check for consistent behavior across dialects. |
| `DECODE(x, k1, v1, ..., d)` | `CASE WHEN x = k1 THEN v1 ... ELSE d END` | `CASE WHEN x = k1 THEN v1 ... ELSE d END` | Note: Oracle `DECODE` treats `NULL = NULL` as true; standard `CASE` does not unless `IS NULL` is used. |
| `COALESCE(...)` / `NULLIF(...)` | Direct | Direct | Standard ANSI NULL functions. |

---

## 3. Numeric & String Type Mappings

For financial and reporting workloads, exact decimal precision is preserved rather than using binary floating-point types (`FLOAT`/`DOUBLE`).

| Oracle Type / Function | PySpark (Spark SQL) | BigQuery SQL | Notes |
|---|---|---|---|
| `NUMBER(p, s)` | `DECIMAL(p, s)` | `NUMERIC(p, s)` | Preserves exact scale `s` and precision `p` for currency/financial aggregations. |
| `NUMBER` (unbounded) | `DECIMAL` | `NUMERIC` | Default decimal/numeric precision in target engine. |
| `VARCHAR2(n)` / `NVARCHAR2(n)` | `STRING` | `STRING` | Mapped to native variable-length string type. |
| `ROUND(x, n)` | `ROUND(x, n)` | `ROUND(x, n)` | Note: Oracle uses `HALF_UP` rounding for `NUMBER`; verify `HALF_EVEN` vs `HALF_UP` in parity rules if needed. |
| `TRUNC(x, n)` (numeric) | `TRUNC(x, n)` | `TRUNC(x, n)` | Preserved when second argument is numeric scale. |

---

## 4. Analytic & Window Function Mappings

Standard ANSI window functions are converted deterministically:

- `ROW_NUMBER() OVER (PARTITION BY ... ORDER BY ...)`
- `RANK() OVER (...)`
- `DENSE_RANK() OVER (...)`
- `SUM(...) OVER (...)`, `AVG(...) OVER (...)`, `COUNT(...) OVER (...)`, `MIN(...) OVER (...)`, `MAX(...) OVER (...)`

**Caveats:**
1. **NULL ordering:** Oracle defaults to `NULLS LAST` for `ASC` and `NULLS FIRST` for `DESC`, whereas Spark and BigQuery default to `NULLS FIRST` for `ASC` and `NULLS LAST` for `DESC`. Specify explicit `NULLS FIRST` / `NULLS LAST` when NULLs appear in `ORDER BY` keys.
2. **Unsupported analytic extensions:** `MODEL` and `MATCH_RECOGNIZE` are rejected by the parser (`is_supported=False`) and routed for manual or AI-assisted review.
