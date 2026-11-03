"""Unit tests for legacylift.converter."""

from __future__ import annotations

import pytest

from legacylift.converter import convert_oracle_sql
from legacylift.models import TargetDialect


def test_convert_oracle_functions_and_types_to_pyspark() -> None:
    sql = """
    SELECT
        NVL(a, 0) AS a_val,
        NVL2(b, 'Y', 'N') AS b_flag,
        DECODE(status, 1, 'OPEN', 2, 'CLOSED', 'UNKNOWN') AS status_lbl,
        SYSDATE AS run_date,
        TRUNC(created_at, 'MM') AS created_month,
        ADD_MONTHS(created_at, 3) AS plus_3m,
        CAST(amount AS NUMBER(12, 2)) AS amt,
        CAST(code AS VARCHAR2(20)) AS code_str
    FROM DUAL
    """
    res = convert_oracle_sql(sql, TargetDialect.PYSPARK)
    assert res.deterministic is True
    assert res.is_verified is False
    assert res.unsupported_constructs == []
    assert res.pyspark_wrapper is not None
    assert "spark.sql(query)" in res.pyspark_wrapper

    out = res.target_sql.upper()
    assert "FROM DUAL" not in out
    assert "COALESCE(A, 0)" in out
    assert "CASE WHEN" in out and "B IS NULL" in out
    assert "CASE WHEN STATUS = 1 THEN 'OPEN'" in out
    assert "CURRENT_DATE()" in out
    assert "DATE_TRUNC('MM', CREATED_AT)" in out
    assert "ADD_MONTHS(CREATED_AT, 3)" in out
    assert "DECIMAL(12, 2)" in out
    assert "STRING" in out

    categories = {n.category for n in res.mapping_notes}
    assert {"date", "null", "numeric", "syntax"}.issubset(categories)


def test_convert_oracle_functions_and_types_to_bigquery() -> None:
    sql = """
    SELECT
        NVL(a, 0) AS a_val,
        NVL2(b, 'Y', 'N') AS b_flag,
        DECODE(status, 1, 'OPEN', 'UNKNOWN') AS status_lbl,
        SYSDATE AS run_date,
        TRUNC(created_at, 'MM') AS m_trunc,
        TRUNC(created_at, 'DD') AS d_trunc,
        TRUNC(created_at, 'YYYY') AS y_trunc,
        ADD_MONTHS(created_at, 3) AS plus_3m,
        CAST(amount AS NUMBER(12, 2)) AS amt,
        CAST(code AS VARCHAR2(20)) AS code_str
    FROM DUAL
    """
    res = convert_oracle_sql(sql, TargetDialect.BIGQUERY)
    assert res.deterministic is True
    assert res.is_verified is False
    assert res.pyspark_wrapper is None
    assert res.unsupported_constructs == []

    out = res.target_sql.upper()
    assert "FROM DUAL" not in out
    assert "COALESCE(A, 0)" in out
    assert "CASE WHEN" in out and "B IS NULL" in out
    assert "CURRENT_DATE()" in out
    assert "DATE_TRUNC(CAST(CREATED_AT AS DATE), MONTH)" in out
    assert "DATE_TRUNC(CAST(CREATED_AT AS DATE), DAY)" in out
    assert "DATE_TRUNC(CAST(CREATED_AT AS DATE), YEAR)" in out
    assert "DATE_ADD(CAST(CREATED_AT AS DATE), INTERVAL 3 MONTH)" in out
    assert "NUMERIC(12, 2)" in out
    assert "STRING" in out


@pytest.mark.parametrize("dialect", [TargetDialect.PYSPARK, TargetDialect.BIGQUERY])
def test_convert_cte_joins_aggregates_and_windows(dialect: TargetDialect) -> None:
    sql = """
    WITH base AS (
        SELECT
            acct_id,
            dept_id,
            SUM(amount) AS total_amt,
            COUNT(*) AS txn_cnt,
            AVG(amount) AS avg_amt,
            MIN(amount) AS min_amt,
            MAX(amount) AS max_amt
        FROM ledger_entries
        GROUP BY acct_id, dept_id
    )
    SELECT
        b.acct_id,
        d.dept_name,
        b.total_amt,
        ROW_NUMBER() OVER (PARTITION BY b.dept_id ORDER BY b.total_amt DESC) AS rn,
        RANK() OVER (ORDER BY b.total_amt DESC) AS rnk,
        DENSE_RANK() OVER (ORDER BY b.total_amt DESC) AS drnk,
        SUM(b.total_amt) OVER (PARTITION BY b.dept_id) AS dept_total
    FROM base b
    LEFT JOIN departments d ON b.dept_id = d.dept_id
    FULL OUTER JOIN regions r ON d.region_id = r.region_id
    """
    res = convert_oracle_sql(sql, dialect)
    assert res.deterministic is True
    assert res.unsupported_constructs == []
    out = res.target_sql.upper()
    assert "WITH BASE AS" in out
    assert "LEFT JOIN DEPARTMENTS" in out
    assert "FULL OUTER JOIN REGIONS" in out
    assert "ROW_NUMBER() OVER" in out
    assert "DENSE_RANK() OVER" in out
    assert any(n.category == "analytic" for n in res.mapping_notes)


@pytest.mark.parametrize(
    "unsupported_sql",
    [
        "SELECT emp_id FROM emp CONNECT BY PRIOR emp_id = mgr_id START WITH mgr_id IS NULL",
        "MERGE INTO t USING s ON (t.id = s.id) WHEN MATCHED THEN UPDATE SET t.v = s.v",
        "SELECT * FROM emp e, dept d WHERE e.dept_id = d.id(+)",
        "SELECT * FROM emp WHERE ROWNUM <= 5",
        "BEGIN SELECT 1 INTO v FROM DUAL; END;",
        "SELECT * FROM sales PIVOT (SUM(amt) FOR qtr IN (1, 2))",
    ],
)
def test_converter_blocks_unsupported_sql(unsupported_sql: str) -> None:
    for dialect in (TargetDialect.PYSPARK, TargetDialect.BIGQUERY):
        res = convert_oracle_sql(unsupported_sql, dialect)
        assert res.deterministic is False
        assert res.is_verified is False
        assert res.target_sql == ""
        assert res.pyspark_wrapper is None
        assert len(res.unsupported_constructs) >= 1
