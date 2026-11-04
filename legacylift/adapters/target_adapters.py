"""Target SQL execution adapters for BigQuery (DuckDB emulator) and PySpark local."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
import re
import shutil
import subprocess
import time
from typing import Any

from legacylift.adapters.base import (
    BaseExecutionAdapter,
    rewrite_function_calls,
)
from legacylift.adapters.duckdb_oracle_emulator import execute_duckdb_query
from legacylift.models import ColumnSchema, ExecutionResult, TargetDialect

_BQ_TYPES_RE = {
    re.compile(r"\bINT64\b", re.IGNORECASE): "BIGINT",
    re.compile(r"\bFLOAT64\b", re.IGNORECASE): "DOUBLE",
    re.compile(r"\bNUMERIC\b", re.IGNORECASE): "DECIMAL(18, 4)",
    re.compile(r"\bBIGNUMERIC\b", re.IGNORECASE): "DECIMAL(38, 9)",
    re.compile(r"\bSTRING\b", re.IGNORECASE): "VARCHAR",
    re.compile(r"\bBOOL\b", re.IGNORECASE): "BOOLEAN",
}


def _rewrite_safe_divide(args: list[str]) -> str:
    if len(args) != 2:
        raise ValueError(f"SAFE_DIVIDE expects 2 arguments, got {len(args)}")
    return f"CASE WHEN ({args[1]}) = 0 THEN NULL ELSE ({args[0]}) / ({args[1]}) END"


def _rewrite_ifnull(args: list[str]) -> str:
    if len(args) != 2:
        raise ValueError(f"IFNULL expects 2 arguments, got {len(args)}")
    return f"COALESCE({args[0]}, {args[1]})"


def _rewrite_bq_date_trunc(args: list[str]) -> str:
    if len(args) != 2:
        raise ValueError(f"DATE_TRUNC expects 2 arguments, got {len(args)}")
    first = args[0].strip()
    second = args[1].strip()
    # BigQuery uses DATE_TRUNC(date_expr, MONTH); DuckDB uses DATE_TRUNC('month', date_expr)
    if second.upper() in ("DAY", "WEEK", "MONTH", "QUARTER", "YEAR"):
        return f"CAST(DATE_TRUNC('{second.lower()}', CAST({first} AS DATE)) AS DATE)"
    return f"CAST(DATE_TRUNC({first}, CAST({second} AS DATE)) AS DATE)"


def _rewrite_bq_date_add(args: list[str]) -> str:
    if len(args) != 2:
        raise ValueError(f"DATE_ADD expects 2 arguments, got {len(args)}")
    return f"CAST(CAST({args[0]} AS DATE) + {args[1]} AS DATE)"


def _rewrite_bq_trunc(args: list[str]) -> str:
    if len(args) == 1:
        return f"TRUNC({args[0]})"
    if len(args) == 2:
        expr = args[0].strip()
        second = args[1].strip()
        try:
            scale = int(second)
            factor = 10 ** abs(scale)
            if scale >= 0:
                return f"CAST(TRUNC(CAST({expr} AS DECIMAL(38, 10)) * {factor}) / {factor} AS DECIMAL(18, 4))"
            return f"CAST(TRUNC(CAST({expr} AS DECIMAL(38, 10)) / {factor}) * {factor} AS DECIMAL(18, 4))"
        except ValueError:
            return f"TRUNC({expr})"
    raise ValueError(f"TRUNC expects 1 or 2 arguments, got {len(args)}")


def translate_bigquery_subset_to_duckdb(sql: str) -> str:
    """Translate BigQuery-subset SQL constructs to DuckDB SQL."""
    translated = sql.replace("`", '"')
    translated = rewrite_function_calls(translated, "SAFE_DIVIDE", _rewrite_safe_divide)
    translated = rewrite_function_calls(translated, "IFNULL", _rewrite_ifnull)
    translated = rewrite_function_calls(translated, "DATE_TRUNC", _rewrite_bq_date_trunc)
    translated = rewrite_function_calls(translated, "DATE_ADD", _rewrite_bq_date_add)
    translated = rewrite_function_calls(translated, "TRUNC", _rewrite_bq_trunc)
    for pattern, replacement in _BQ_TYPES_RE.items():
        translated = pattern.sub(replacement, translated)
    return translated


class BigQueryEmulatorAdapter(BaseExecutionAdapter):
    """DuckDB-backed local emulator for BigQuery Standard SQL (NOT Google BigQuery)."""

    adapter_name = "bigquery_emulator"
    is_real_oracle = False
    engine_label = "DuckDB BigQuery-Subset Local Emulator (NOT Google BigQuery)"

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
        translated_sql = translate_bigquery_subset_to_duckdb(clean_sql)
        bound_sql, bound_values = self.bind_named_parameters(
            translated_sql, parameters, allow_at_prefix=True
        )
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


def _format_spark_literal(value: Any) -> str:
    """Safely format a bound parameter value as a Spark SQL literal."""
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


class PySparkTargetAdapter(BaseExecutionAdapter):
    """Local PySpark SparkSession SQL execution adapter with graceful Java fallback."""

    adapter_name = "pyspark_local"
    is_real_oracle = False
    engine_label = "PySpark Local SQL Engine (SparkSession)"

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
        bound_sql, bound_values = self.bind_named_parameters(clean_sql, parameters)

        # Substitute ? placeholders with safely formatted Spark SQL literals
        if bound_values:
            parts = bound_sql.split("?")
            if len(parts) - 1 != len(bound_values):
                raise ValueError("Parameter placeholder count mismatch.")
            rebuilt: list[str] = []
            for idx, part in enumerate(parts[:-1]):
                rebuilt.append(part)
                rebuilt.append(_format_spark_literal(bound_values[idx]))
            rebuilt.append(parts[-1])
            bound_sql = "".join(rebuilt)

        start = time.perf_counter()
        spark = None
        try:
            java_bin = shutil.which("java")
            if not java_bin:
                raise RuntimeError("Java runtime not found on PATH.")
            proc = subprocess.run(
                [java_bin, "-version"],
                capture_output=True,
                text=True,
                timeout=min(3.0, float(timeout_seconds)),
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"Java runtime returned exit code {proc.returncode}."
                )

            from pyspark.sql import SparkSession

            spark = (
                SparkSession.builder.master("local[1]")
                .appName("LegacyLift-Parity")
                .config("spark.driver.memory", f"{int(memory_limit_mb)}m")
                .config("spark.ui.enabled", "false")
                .config("spark.sql.execution.arrow.pyspark.enabled", "false")
                .getOrCreate()
            )
            for table_name, rows in dataset.items():
                if rows:
                    df = spark.createDataFrame(rows)
                    df.createOrReplaceTempView(table_name)

            result_df = spark.sql(bound_sql)
            schema_fields = [
                ColumnSchema(
                    name=field.name,
                    data_type=field.dataType.simpleString().upper(),
                    nullable=field.nullable,
                )
                for field in result_df.schema.fields
            ]
            collected = result_df.limit(max_rows).collect()
            rows_out = [row.asDict(recursive=True) for row in collected]
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            return ExecutionResult(
                adapter_name=self.adapter_name,
                is_real_oracle=self.is_real_oracle,
                engine_label=self.engine_label,
                columns=schema_fields,
                rows=rows_out,
                row_count=len(rows_out),
                elapsed_ms=round(elapsed_ms, 3),
                parameters=dict(parameters or {}),
                read_only_enforced=True,
                timeout_seconds=timeout_seconds,
                memory_limit_mb=memory_limit_mb,
                error=None,
            )
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - start) * 1000.0
            return ExecutionResult(
                adapter_name=self.adapter_name,
                is_real_oracle=self.is_real_oracle,
                engine_label=self.engine_label,
                columns=[],
                rows=[],
                row_count=0,
                elapsed_ms=round(elapsed_ms, 3),
                parameters=dict(parameters or {}),
                read_only_enforced=True,
                timeout_seconds=timeout_seconds,
                memory_limit_mb=memory_limit_mb,
                error=f"PySpark local execution unavailable or failed: {exc}",
            )


def get_target_adapter(dialect: TargetDialect) -> BaseExecutionAdapter:
    """Factory returning the execution adapter for a given TargetDialect."""
    if dialect == TargetDialect.BIGQUERY:
        return BigQueryEmulatorAdapter()
    if dialect == TargetDialect.PYSPARK:
        return PySparkTargetAdapter()
    raise ValueError(f"Unsupported target dialect: {dialect}")
