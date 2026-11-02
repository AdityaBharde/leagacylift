"""Unit tests for legacylift.parser."""

from __future__ import annotations

import pytest

from legacylift.parser import compute_source_hash, parse_oracle_sql


def test_compute_source_hash_normalizes_whitespace() -> None:
    sql_a = "  SELECT   emp_id,\n  dept_id\tFROM   hr.employees  "
    sql_b = "SELECT emp_id, dept_id FROM hr.employees"
    assert compute_source_hash(sql_a) == compute_source_hash(sql_b)
    assert len(compute_source_hash(sql_a)) == 64


def test_parse_supported_cte_joins_and_windows() -> None:
    sql = """
    WITH dept_totals AS (
        SELECT dept_id, SUM(salary) AS total_sal
        FROM hr.employees
        GROUP BY dept_id
    )
    SELECT
        e.emp_id,
        NVL(e.bonus, 0) AS bonus,
        ROW_NUMBER() OVER (PARTITION BY e.dept_id ORDER BY e.salary DESC) AS rn
    FROM hr.employees e
    INNER JOIN dept_totals dt ON e.dept_id = dt.dept_id
    LEFT JOIN hr.departments d ON e.dept_id = d.dept_id
    CROSS JOIN hr.calendar c
    """
    res = parse_oracle_sql(sql)
    assert res.is_supported is True
    assert res.statement_count == 1
    assert res.statement_types == ["SELECT"]
    assert res.ctes == ["DEPT_TOTALS"]
    assert "DEPT_TOTALS" not in res.tables
    assert set(res.tables) == {"HR.EMPLOYEES", "HR.DEPARTMENTS", "HR.CALENDAR"}
    assert "EMP_ID" in res.columns
    assert "SALARY" in res.columns
    assert "SUM" in res.functions
    assert "ROW_NUMBER" in res.functions
    assert res.joins == ["INNER", "LEFT", "CROSS"]
    assert res.unsupported_constructs == []


def test_case_end_and_model_column_not_falsely_flagged() -> None:
    sql = """
    SELECT
        model,
        CASE WHEN status = 'A' THEN 1 ELSE 0 END AS is_active
    FROM inventory.cars
    """
    res = parse_oracle_sql(sql)
    assert res.is_supported is True
    assert res.unsupported_constructs == []


@pytest.mark.parametrize(
    ("name", "sql", "expected_code_prefix"),
    [
        ("empty_sql", "   \n\t  ", "EMPTY_SQL"),
        (
            "multi_statement",
            "SELECT 1 FROM DUAL; SELECT 2 FROM DUAL;",
            "MULTI_STATEMENT",
        ),
        (
            "connect_by",
            "SELECT emp_id, LEVEL, SYS_CONNECT_BY_PATH(name, '/') FROM emp CONNECT BY PRIOR emp_id = mgr_id START WITH mgr_id IS NULL",
            "CONNECT_BY",
        ),
        (
            "legacy_outer_join",
            "SELECT e.id, d.name FROM emp e, dept d WHERE e.dept_id = d.id(+)",
            "LEGACY_OUTER_JOIN",
        ),
        (
            "rownum",
            "SELECT * FROM emp WHERE ROWNUM <= 10",
            "ORACLE_ROWNUM",
        ),
        (
            "dblink",
            "SELECT * FROM emp@prod_db",
            "ORACLE_DBLINK",
        ),
        (
            "pivot",
            "SELECT * FROM sales PIVOT (SUM(amount) FOR region IN ('US', 'EU'))",
            "ORACLE_PIVOT",
        ),
        (
            "unpivot",
            "SELECT * FROM quarterly UNPIVOT (rev FOR qtr IN (q1, q2))",
            "ORACLE_PIVOT",
        ),
        (
            "match_recognize",
            "SELECT * FROM ticks MATCH_RECOGNIZE (ORDER BY ts MEASURES FIRST(a) AS x PATTERN (A B) DEFINE A AS a > 0)",
            "MATCH_RECOGNIZE",
        ),
        (
            "model_clause",
            "SELECT * FROM sales MODEL DIMENSION BY (region) MEASURES (amount) RULES (amount['US'] = 100)",
            "ORACLE_MODEL",
        ),
        (
            "recursive_with_keyword",
            "WITH RECURSIVE cte(n) AS (SELECT 1 FROM DUAL UNION ALL SELECT n + 1 FROM cte WHERE n < 5) SELECT * FROM cte",
            "RECURSIVE_WITH",
        ),
        (
            "recursive_with_self_ref",
            "WITH cte(n) AS (SELECT 1 FROM DUAL UNION ALL SELECT n + 1 FROM cte WHERE n < 5) SELECT * FROM cte",
            "RECURSIVE_WITH",
        ),
        (
            "merge_dml",
            "MERGE INTO target t USING src s ON (t.id = s.id) WHEN MATCHED THEN UPDATE SET t.val = s.val",
            "UNSUPPORTED_DML_DDL_MERGE",
        ),
        (
            "insert_dml",
            "INSERT INTO emp (id, name) VALUES (1, 'Alice')",
            "UNSUPPORTED_DML_DDL_INSERT",
        ),
        (
            "update_dml",
            "UPDATE emp SET salary = salary * 1.1 WHERE dept_id = 10",
            "UNSUPPORTED_DML_DDL_UPDATE",
        ),
        (
            "delete_dml",
            "DELETE FROM emp WHERE id = 1",
            "UNSUPPORTED_DML_DDL_DELETE",
        ),
        (
            "create_ddl",
            "CREATE TABLE tmp_emp AS SELECT * FROM emp",
            "UNSUPPORTED_DML_DDL_CREATE",
        ),
        (
            "truncate_ddl",
            "TRUNCATE TABLE tmp_emp",
            "UNSUPPORTED_DDL_TRUNCATE",
        ),
        (
            "plsql_block",
            "BEGIN SELECT 1 INTO v_cnt FROM DUAL; END;",
            "PLSQL_BLOCK",
        ),
        (
            "plsql_procedure",
            "CREATE OR REPLACE PROCEDURE p_test AS BEGIN NULL; END;",
            "PLSQL_PROGRAM",
        ),
        (
            "plsql_cursor_loop",
            "DECLARE CURSOR c1 IS SELECT id FROM emp; BEGIN FOR r IN c1 LOOP NULL; END LOOP; END;",
            "PLSQL_CURSOR",
        ),
        (
            "plsql_execute_immediate",
            "BEGIN EXECUTE IMMEDIATE 'TRUNCATE TABLE tmp'; END;",
            "PLSQL_EXECUTE_IMMEDIATE",
        ),
    ],
)
def test_reject_unsupported_constructs(
    name: str, sql: str, expected_code_prefix: str
) -> None:
    res = parse_oracle_sql(sql)
    assert res.is_supported is False, f"{name} should be unsupported"
    assert any(c.severity == "error" for c in res.unsupported_constructs)
    codes = {c.code for c in res.unsupported_constructs}
    assert any(code.startswith(expected_code_prefix) for code in codes), (
        f"Expected code starting with {expected_code_prefix}, got {codes}"
    )


def test_comments_containing_keywords_do_not_trigger_false_positives() -> None:
    sql = """
    -- Previously used CONNECT BY and ROWNUM and BEGIN
    /* Also avoided (+) and MERGE */
    SELECT id, name FROM hr.employees
    """
    res = parse_oracle_sql(sql)
    assert res.is_supported is True
    assert res.tables == ["HR.EMPLOYEES"]
