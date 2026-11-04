"""DuckDB-backed local Oracle-subset SQL emulator (NOT Oracle Database Free)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import re
import threading
import time
from typing import Any

import duckdb

from legacylift.adapters.base import (
    BaseExecutionAdapter,
    rewrite_function_calls,
)
from legacylift.models import ColumnSchema, ExecutionResult

_FROM_DUAL_RE = re.compile(r"\bFROM\s+DUAL\b", re.IGNORECASE)
_SYSDATE_RE = re.compile(r"\bSYSDATE\b", re.IGNORECASE)
_SYSTIMESTAMP_RE = re.compile(r"\bSYSTIMESTAMP\b", re.IGNORECASE)


def _infer_duckdb_type(values: list[Any]) -> str:
    """Infer a deterministic DuckDB column type from non-null Python values."""
    non_null = [v for v in values if v is not None]
    if not non_null:
        return "VARCHAR"
    sample = non_null[0]
    if isinstance(sample, bool):
        return "BOOLEAN"
    if isinstance(sample, int):
        return "BIGINT"
    if isinstance(sample, Decimal):
        return "DECIMAL(18, 4)"
    if isinstance(sample, float):
        return "DOUBLE"
    if isinstance(sample, datetime):
        return "TIMESTAMP"
    if isinstance(sample, date):
        return "DATE"
    return "VARCHAR"


def _sql_literal(value: Any) -> str:
    """Format a Python value as a safe DuckDB SQL literal for fixture loading."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, Decimal)):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, datetime):
        return f"TIMESTAMP '{value.isoformat()}'"
    if isinstance(value, date):
        return f"DATE '{value.isoformat()}'"
    escaped = str(value).replace("'", "''")
    return f"'{escaped}'"


def load_dataset_into_duckdb(
    conn: duckdb.DuckDBPyConnection,
    dataset: dict[str, list[dict[str, Any]]],
) -> None:
    """Create and populate typed tables in an isolated DuckDB connection."""
    for table_name, rows in dataset.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table_name):
            raise ValueError(f"Invalid table name: '{table_name}'")
        if not rows:
            continue
        columns = list(rows[0].keys())
        col_defs: list[str] = []
        for col in columns:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", col):
                raise ValueError(f"Invalid column name: '{col}'")
            col_type = _infer_duckdb_type([r.get(col) for r in rows])
            col_defs.append(f'"{col}" {col_type}')

        conn.execute(f'CREATE TABLE "{table_name}" ({", ".join(col_defs)})')
        chunk_size = 500
        for start_idx in range(0, len(rows), chunk_size):
            chunk = rows[start_idx : start_idx + chunk_size]
            row_tuples = [
                "(" + ", ".join(_sql_literal(r.get(col)) for col in columns) + ")"
                for r in chunk
            ]
            insert_sql = f'INSERT INTO "{table_name}" VALUES {", ".join(row_tuples)}'
            conn.execute(insert_sql)


def execute_duckdb_query(
    *,
    adapter_name: str,
    is_real_oracle: bool,
    engine_label: str,
    sql: str,
    dataset: dict[str, list[dict[str, Any]]],
    bound_params: list[Any],
    raw_parameters: dict[str, Any],
    timeout_seconds: float,
    max_rows: int,
    memory_limit_mb: int,
) -> ExecutionResult:
    """Execute a translated read-only query in an isolated DuckDB memory instance."""
    start = time.perf_counter()
    conn = duckdb.connect(":memory:")
    timed_out = False

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        try:
            conn.interrupt()
        except Exception:
            pass

    timer = threading.Timer(timeout_seconds, _on_timeout)
    try:
        conn.execute(f"PRAGMA memory_limit='{int(memory_limit_mb)}MB'")
        conn.execute("PRAGMA threads=2")
        load_dataset_into_duckdb(conn, dataset)

        timer.start()
        cursor = conn.execute(sql, bound_params) if bound_params else conn.execute(sql)
        description = cursor.description or []
        col_names = [desc[0] for desc in description]
        col_schemas = [
            ColumnSchema(name=desc[0], data_type=str(desc[1]), nullable=True)
            for desc in description
        ]
        fetched = cursor.fetchmany(max_rows)
        rows = [dict(zip(col_names, row)) for row in fetched]
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return ExecutionResult(
            adapter_name=adapter_name,
            is_real_oracle=is_real_oracle,
            engine_label=engine_label,
            columns=col_schemas,
            rows=rows,
            row_count=len(rows),
            elapsed_ms=round(elapsed_ms, 3),
            parameters=raw_parameters,
            read_only_enforced=True,
            timeout_seconds=timeout_seconds,
            memory_limit_mb=memory_limit_mb,
            error=None,
        )
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        err_msg = (
            f"Query timed out after {timeout_seconds}s"
            if timed_out
            else str(exc)
        )
        return ExecutionResult(
            adapter_name=adapter_name,
            is_real_oracle=is_real_oracle,
            engine_label=engine_label,
            columns=[],
            rows=[],
            row_count=0,
            elapsed_ms=round(elapsed_ms, 3),
            parameters=raw_parameters,
            read_only_enforced=True,
            timeout_seconds=timeout_seconds,
            memory_limit_mb=memory_limit_mb,
            error=err_msg,
        )
    finally:
        timer.cancel()
        conn.close()


def _rewrite_nvl(args: list[str]) -> str:
    if len(args) != 2:
        raise ValueError(f"NVL expects 2 arguments, got {len(args)}")
    return f"COALESCE({args[0]}, {args[1]})"


def _rewrite_nvl2(args: list[str]) -> str:
    if len(args) != 3:
        raise ValueError(f"NVL2 expects 3 arguments, got {len(args)}")
    return f"CASE WHEN ({args[0]}) IS NOT NULL THEN ({args[1]}) ELSE ({args[2]}) END"


def _rewrite_decode(args: list[str]) -> str:
    if len(args) < 3:
        raise ValueError(f"DECODE expects at least 3 arguments, got {len(args)}")
    expr = args[0]
    pairs = args[1:]
    parts = [f"CASE ({expr})"]
    i = 0
    while i + 1 < len(pairs):
        parts.append(f"WHEN {pairs[i]} THEN {pairs[i + 1]}")
        i += 2
    if i < len(pairs):
        parts.append(f"ELSE {pairs[i]}")
    else:
        parts.append("ELSE NULL")
    parts.append("END")
    return " ".join(parts)


def _rewrite_add_months(args: list[str]) -> str:
    if len(args) != 2:
        raise ValueError(f"ADD_MONTHS expects 2 arguments, got {len(args)}")
    return f"CAST(CAST({args[0]} AS DATE) + CAST({args[1]} AS INTEGER) * INTERVAL '1 month' AS DATE)"


def _rewrite_trunc(args: list[str]) -> str:
    if len(args) == 1:
        return f"TRUNC({args[0]})"
    if len(args) == 2:
        fmt = args[1].strip().upper()
        if fmt in ("'MM'", "'MON'", "'MONTH'"):
            return f"CAST(DATE_TRUNC('month', CAST({args[0]} AS DATE)) AS DATE)"
        if fmt in ("'YYYY'", "'YY'", "'YEAR'"):
            return f"CAST(DATE_TRUNC('year', CAST({args[0]} AS DATE)) AS DATE)"
        if fmt in ("'DD'", "'D'"):
            return f"CAST({args[0]} AS DATE)"
        # Numeric TRUNC(x, scale)
        scale = args[1].strip()
        return (
            f"CAST(TRUNC(CAST({args[0]} AS DECIMAL(18, 6)) * POWER(10, {scale})) "
            f"/ POWER(10, {scale}) AS DECIMAL(18, 4))"
        )
    raise ValueError(f"TRUNC expects 1 or 2 arguments, got {len(args)}")


def translate_oracle_subset_to_duckdb(sql: str) -> str:
    """Translate supported Oracle-subset SQL constructs to DuckDB SQL."""
    translated = _FROM_DUAL_RE.sub("", sql)
    translated = _SYSDATE_RE.sub("CURRENT_DATE", translated)
    translated = _SYSTIMESTAMP_RE.sub("CURRENT_TIMESTAMP", translated)
    translated = rewrite_function_calls(translated, "NVL2", _rewrite_nvl2)
    translated = rewrite_function_calls(translated, "NVL", _rewrite_nvl)
    translated = rewrite_function_calls(translated, "DECODE", _rewrite_decode)
    translated = rewrite_function_calls(translated, "ADD_MONTHS", _rewrite_add_months)
    translated = rewrite_function_calls(translated, "TRUNC", _rewrite_trunc)
    return translated


class OracleEmulatorAdapter(BaseExecutionAdapter):
    """DuckDB-backed local emulator for an Oracle SQL subset (NOT Oracle Database Free)."""

    adapter_name = "oracle_emulator"
    is_real_oracle = False
    engine_label = "DuckDB Oracle-Subset Local Emulator (NOT Oracle Database Free)"

    def execute(
        self,
        sql: str,
        dataset: dict[str, list[dict[str, Any]]],
        parameters: dict[str, Any] | None = None,
        timeout_seconds: float = 30.0,
        max_rows: int = 10000,
        memory_limit_mb: int = 512,
    ) -> ExecutionResult:
        clean_sql = self.validate_read_only(sql)
        translated_sql = translate_oracle_subset_to_duckdb(clean_sql)
        bound_sql, bound_values = self.bind_named_parameters(translated_sql, parameters)
        return execute_duckdb_query(
            adapter_name=self.adapter_name,
            is_real_oracle=self.is_real_oracle,
            engine_label=self.engine_label,
            sql=bound_sql,
            dataset=dataset,
            bound_params=bound_values,
            raw_parameters=dict(parameters or {}),
            timeout_seconds=timeout_seconds,
            max_rows=max_rows,
            memory_limit_mb=memory_limit_mb,
        )
