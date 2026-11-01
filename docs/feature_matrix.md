# LegacyLift AI — Supported Oracle SQL Feature Matrix

| Category | Construct | Status | PySpark Mapping | BigQuery Mapping | Notes |
|---|---|---|---|---|---|
| **Queries** | `SELECT`, `FROM`, `WHERE`, `GROUP BY`, `HAVING`, `ORDER BY` | Supported | Direct | Direct | Standard ANSI SQL |
| **CTEs** | `WITH cte AS (...)` (non-recursive) | Supported | Direct | Direct | Recursive `WITH` flagged |
| **Joins** | `INNER`, `LEFT`, `RIGHT`, `FULL OUTER`, `CROSS` | Supported | Direct | Direct | ANSI `JOIN` syntax only |
| **Legacy Joins** | Oracle `(+)` outer join operator | **Rejected** | Flagged | Flagged | Must rewrite to ANSI `LEFT/RIGHT JOIN` |
| **Conditionals** | `CASE WHEN ... THEN ... ELSE ... END`, `DECODE(...)` | Supported | `CASE WHEN` | `CASE WHEN` | `DECODE` normalized to `CASE` |
| **NULL Handling** | `NVL(a, b)`, `NVL2(a, b, c)`, `COALESCE(...)`, `NULLIF(...)` | Supported | `COALESCE(a, b)`, `CASE WHEN a IS NOT NULL ...` | `IFNULL` / `COALESCE`, `CASE WHEN` | Empty string `''` vs `NULL` caveat documented |
| **Numeric** | `ROUND(x, n)`, `TRUNC(x, n)`, `MOD(a, b)`, `ABS`, `CEIL`, `FLOOR`, `CAST(... AS NUMBER(p,s))` | Supported | `ROUND`, `CAST(... AS DECIMAL(p,s))` | `ROUND`, `TRUNC`, `MOD`, `NUMERIC(p,s)` | `DECIMAL`/`NUMERIC` used for currency |
| **Dates** | `SYSDATE`, `TRUNC(dt, 'MM'/'DD'/'YYYY')`, `TO_DATE`, `ADD_MONTHS`, `MONTHS_BETWEEN`, `EXTRACT` | Supported | `CURRENT_DATE()`, `DATE_TRUNC(...)`, `TO_DATE`, `ADD_MONTHS`, `MONTHS_BETWEEN` | `CURRENT_DATE()`, `DATE_TRUNC(...)`, `PARSE_DATE`, `DATE_ADD`, `DATE_DIFF` | Boundary behavior documented |
| **Aggregates** | `SUM`, `COUNT`, `AVG`, `MIN`, `MAX`, `COUNT(DISTINCT ...)` | Supported | Direct | Direct | Empty-set `SUM` returns `NULL` |
| **Analytics** | `ROW_NUMBER()`, `RANK()`, `DENSE_RANK()`, `SUM/AVG/COUNT OVER (PARTITION BY ... ORDER BY ...)` | Supported | Direct Window | Direct Window | Complex `MODEL` / `MATCH_RECOGNIZE` rejected |
| **Hierarchical** | `CONNECT BY`, `START WITH`, `LEVEL`, `SYS_CONNECT_BY_PATH` | **Rejected** | Flagged | Flagged | Requires manual/AI-assisted recursive CTE |
| **DML / DDL** | `MERGE`, `INSERT`, `UPDATE`, `DELETE`, `CREATE`, `DROP`, `TRUNCATE` | **Rejected** | Flagged | Flagged | Read-only reporting queries only |
| **PL/SQL** | `DECLARE`/`BEGIN`/`END`, `CURSOR`, `LOOP`, `FOR`, `IF/ELSIF`, `EXECUTE IMMEDIATE`, `CREATE PROCEDURE` | **Rejected** | Flagged | Flagged | Procedural blocks flagged for AI/manual review |
| **Oracle-specific** | `ROWNUM`, `PIVOT`, `UNPIVOT`, `MODEL`, `DBLINK (@)` | **Rejected** | Flagged | Flagged | Flagged as unsupported |
