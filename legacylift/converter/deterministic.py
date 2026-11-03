"""Deterministic AST-based converter for supported Oracle SQL queries."""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

from legacylift.models import (
    ConversionMappingNote,
    ConversionResult,
    ParseResult,
    TargetDialect,
)
from legacylift.parser.oracle_parser import _strip_comments_and_literals, parse_oracle_sql

_BIGQUERY_TRUNC_UNITS: dict[str, str] = {
    "DD": "DAY",
    "D": "DAY",
    "DAY": "DAY",
    "MM": "MONTH",
    "MON": "MONTH",
    "MONTH": "MONTH",
    "YYYY": "YEAR",
    "YY": "YEAR",
    "RRRR": "YEAR",
    "YEAR": "YEAR",
    "Q": "QUARTER",
    "WW": "WEEK",
    "IW": "ISOWEEK",
    "W": "WEEK",
}


def _add_note(
    notes: list[ConversionMappingNote],
    seen: set[tuple[str, str, str]],
    source_construct: str,
    target_construct: str,
    category: str,
    note_text: str = "",
) -> None:
    key = (source_construct, target_construct, category)
    if key in seen:
        return
    seen.add(key)
    notes.append(
        ConversionMappingNote(
            source_construct=source_construct,
            target_construct=target_construct,
            category=category,  # type: ignore[arg-type]
            notes=note_text,
        )
    )


def _build_pyspark_wrapper(target_sql: str) -> str:
    indented = "\n".join(f"        {line}" if line else "" for line in target_sql.splitlines())
    return (
        "from pyspark.sql import DataFrame, SparkSession\n\n\n"
        "def run_query(spark: SparkSession) -> DataFrame:\n"
        '    query = """\n'
        f"{indented}\n"
        '    """\n'
        "    return spark.sql(query)\n"
    )


def _is_date_trunc_unit(unit_node: exp.Expression | None) -> bool:
    if unit_node is None:
        return False
    raw = (unit_node.name or "").strip().upper()
    return raw in _BIGQUERY_TRUNC_UNITS or raw in {"HH", "HH24", "MI", "SS"}


def _transform_ast(
    root: exp.Expression,
    target_dialect: TargetDialect,
    stripped_sql: str,
    notes: list[ConversionMappingNote],
    seen_notes: set[tuple[str, str, str]],
    warnings: list[str],
) -> exp.Expression:
    """Apply deterministic AST transformations for the target dialect."""

    # 1. Remove FROM DUAL when used as a dummy table
    for select in root.find_all(exp.Select):
        from_clause = select.args.get("from")
        if (
            from_clause is not None
            and isinstance(from_clause.this, exp.Table)
            and from_clause.this.name.upper() == "DUAL"
            and not from_clause.this.db
            and not from_clause.this.catalog
            and not select.args.get("joins")
        ):
            select.set("from", None)
            _add_note(
                notes,
                seen_notes,
                "FROM DUAL",
                "(omitted)",
                "syntax",
                "Oracle dummy table DUAL removed in target dialect.",
            )

    # 2. Record DECODE -> CASE mapping note (SQLGlot parses DECODE into exp.Case)
    if re.search(r"\bDECODE\s*\(", stripped_sql, re.IGNORECASE):
        _add_note(
            notes,
            seen_notes,
            "DECODE(expr, ...)",
            "CASE WHEN ... ELSE ... END",
            "syntax",
            "Oracle DECODE (where NULL matches NULL) converted to ANSI CASE expression.",
        )

    # 3. Record NVL -> COALESCE mapping note
    for coal in root.find_all(exp.Coalesce):
        if coal.args.get("is_nvl"):
            _add_note(
                notes,
                seen_notes,
                "NVL(a, b)",
                "COALESCE(a, b)",
                "null",
                "Oracle treats empty string '' as NULL; target dialect treats '' as non-NULL.",
            )

    # 4. NVL2(a, b, c) -> CASE WHEN NOT a IS NULL THEN b ELSE c END
    for nvl2 in list(root.find_all(exp.Nvl2)):
        cond = exp.Not(this=exp.Is(this=nvl2.this.copy(), expression=exp.Null()))
        case_expr = exp.Case(
            ifs=[exp.If(this=cond, true=nvl2.args["true"].copy())],
            default=nvl2.args["false"].copy(),
        )
        nvl2.replace(case_expr)
        _add_note(
            notes,
            seen_notes,
            "NVL2(a, b, c)",
            "CASE WHEN a IS NOT NULL THEN b ELSE c END",
            "null",
            "NVL2 expanded to explicit NULL-check CASE expression.",
        )

    # 5. SYSDATE -> CURRENT_DATE()
    has_sysdate = bool(re.search(r"\bSYSDATE\b", stripped_sql, re.IGNORECASE))
    if has_sysdate:
        for ts in list(root.find_all(exp.CurrentTimestamp)):
            if not ts.this:
                ts.replace(exp.Anonymous(this="CURRENT_DATE"))
        _add_note(
            notes,
            seen_notes,
            "SYSDATE",
            "CURRENT_DATE()",
            "date",
            "Oracle SYSDATE includes time component; CURRENT_DATE() returns date.",
        )

    # 6. TRUNC(dt, fmt) -> DATE_TRUNC(...)
    for dt_node in list(root.find_all(exp.DateTrunc)):
        unit_node = dt_node.args.get("unit")
        if not _is_date_trunc_unit(unit_node):
            # Numeric TRUNC(num, scale) parsed as DateTrunc by SQLGlot
            exprs = [dt_node.this.copy()]
            if unit_node is not None:
                # SQLGlot stores numeric scale as string literal in unit; convert back to number if digits
                raw_unit = unit_node.name
                if raw_unit and raw_unit.lstrip("-").isdigit():
                    exprs.append(exp.Literal.number(raw_unit))
                else:
                    exprs.append(unit_node.copy())
            dt_node.replace(exp.Anonymous(this="TRUNC", expressions=exprs))
            _add_note(
                notes,
                seen_notes,
                "TRUNC(x, n)",
                "TRUNC(x, n)",
                "numeric",
                "Numeric truncation preserved.",
            )
            continue

        fmt_raw = (unit_node.name or "DD").strip().upper()
        if target_dialect == TargetDialect.PYSPARK:
            replacement = exp.Anonymous(
                this="DATE_TRUNC",
                expressions=[exp.Literal.string(fmt_raw), dt_node.this.copy()],
            )
            dt_node.replace(replacement)
            _add_note(
                notes,
                seen_notes,
                f"TRUNC(dt, '{fmt_raw}')",
                f"DATE_TRUNC('{fmt_raw}', dt)",
                "date",
                "Spark DATE_TRUNC takes format string first and returns timestamp.",
            )
        else:
            bq_part = _BIGQUERY_TRUNC_UNITS.get(fmt_raw, fmt_raw)
            replacement = exp.Anonymous(
                this="DATE_TRUNC",
                expressions=[
                    exp.cast(dt_node.this.copy(), "DATE"),
                    exp.Var(this=bq_part),
                ],
            )
            dt_node.replace(replacement)
            _add_note(
                notes,
                seen_notes,
                f"TRUNC(dt, '{fmt_raw}')",
                f"DATE_TRUNC(CAST(dt AS DATE), {bq_part})",
                "date",
                "BigQuery DATE_TRUNC requires DATE/TIMESTAMP expression first and unquoted date_part.",
            )

    # 7. ADD_MONTHS(d, n)
    for add_m in list(root.find_all(exp.AddMonths)):
        if target_dialect == TargetDialect.PYSPARK:
            _add_note(
                notes,
                seen_notes,
                "ADD_MONTHS(d, n)",
                "ADD_MONTHS(d, n)",
                "date",
                "Spark SQL supports ADD_MONTHS directly.",
            )
        else:
            replacement = exp.DateAdd(
                this=exp.cast(add_m.this.copy(), "DATE"),
                expression=add_m.expression.copy(),
                unit=exp.Var(this="MONTH"),
            )
            add_m.replace(replacement)
            _add_note(
                notes,
                seen_notes,
                "ADD_MONTHS(d, n)",
                "DATE_ADD(CAST(d AS DATE), INTERVAL n MONTH)",
                "date",
                "Oracle ADD_MONTHS mapped to BigQuery DATE_ADD with INTERVAL MONTH.",
            )

    # 8. MONTHS_BETWEEN(d1, d2)
    for mb in list(root.find_all(exp.MonthsBetween)):
        if target_dialect == TargetDialect.PYSPARK:
            _add_note(
                notes,
                seen_notes,
                "MONTHS_BETWEEN(d1, d2)",
                "MONTHS_BETWEEN(d1, d2)",
                "date",
                "Spark SQL supports MONTHS_BETWEEN directly.",
            )
        else:
            replacement = exp.Anonymous(
                this="DATE_DIFF",
                expressions=[
                    exp.cast(mb.this.copy(), "DATE"),
                    exp.cast(mb.expression.copy(), "DATE"),
                    exp.Var(this="MONTH"),
                ],
            )
            mb.replace(replacement)
            _add_note(
                notes,
                seen_notes,
                "MONTHS_BETWEEN(d1, d2)",
                "DATE_DIFF(CAST(d1 AS DATE), CAST(d2 AS DATE), MONTH)",
                "date",
                "BigQuery DATE_DIFF returns integer month boundaries rather than Oracle fractional months.",
            )
            warnings.append(
                "MONTHS_BETWEEN mapped to BigQuery DATE_DIFF(..., MONTH); verify fractional month expectations."
            )

    # 9. Data types: NUMBER(p, s) and VARCHAR2(n)
    for dtype in list(root.find_all(exp.DataType)):
        if dtype.this == exp.DataType.Type.DECIMAL:
            params = [p.sql() for p in dtype.expressions]
            if target_dialect == TargetDialect.PYSPARK:
                target_type = f"DECIMAL({', '.join(params)})" if params else "DECIMAL"
                _add_note(
                    notes,
                    seen_notes,
                    "NUMBER(p, s)",
                    target_type,
                    "numeric",
                    "Oracle NUMBER mapped to Spark DECIMAL for exact financial arithmetic.",
                )
            else:
                if params:
                    target_type = f"NUMERIC({', '.join(params)})"
                    dtype.replace(exp.Var(this=target_type))
                else:
                    target_type = "NUMERIC"
                _add_note(
                    notes,
                    seen_notes,
                    "NUMBER(p, s)",
                    target_type,
                    "numeric",
                    "Oracle NUMBER mapped to BigQuery NUMERIC for exact financial arithmetic.",
                )
        elif dtype.this in (exp.DataType.Type.VARCHAR, exp.DataType.Type.NVARCHAR):
            if target_dialect == TargetDialect.PYSPARK:
                dtype.replace(exp.DataType.build("STRING"))
                _add_note(
                    notes,
                    seen_notes,
                    "VARCHAR2(n)",
                    "STRING",
                    "syntax",
                    "Oracle VARCHAR2 mapped to Spark STRING.",
                )
            else:
                _add_note(
                    notes,
                    seen_notes,
                    "VARCHAR2(n)",
                    "STRING",
                    "syntax",
                    "Oracle VARCHAR2 mapped to BigQuery STRING.",
                )

    # 10. Analytic / Window functions
    if root.find(exp.Window) is not None:
        _add_note(
            notes,
            seen_notes,
            "ANALYTIC_FUNCTION OVER (...)",
            "ANALYTIC_FUNCTION OVER (...)",
            "analytic",
            "Window specification preserved; verify NULLS FIRST/LAST ordering in target dialect.",
        )

    return root


def convert_oracle_sql(
    sql: str,
    target_dialect: TargetDialect,
    parse_result: ParseResult | None = None,
) -> ConversionResult:
    """Deterministically convert supported Oracle SQL to PySpark or BigQuery SQL."""
    parsed = parse_result if parse_result is not None else parse_oracle_sql(sql)

    if not parsed.is_supported:
        return ConversionResult(
            target_dialect=target_dialect,
            source_hash=parsed.source_hash,
            target_sql="",
            pyspark_wrapper=None,
            deterministic=False,
            is_verified=False,
            unsupported_constructs=list(parsed.unsupported_constructs),
            mapping_notes=[],
            warnings=["Conversion blocked: unsupported Oracle SQL constructs detected."],
        )

    ast = sqlglot.parse_one(sql, read="oracle")
    stripped_sql = _strip_comments_and_literals(sql)
    notes: list[ConversionMappingNote] = []
    seen_notes: set[tuple[str, str, str]] = set()
    warnings: list[str] = []

    transformed = _transform_ast(
        ast,
        target_dialect=target_dialect,
        stripped_sql=stripped_sql,
        notes=notes,
        seen_notes=seen_notes,
        warnings=warnings,
    )

    sqlglot_dialect = "spark" if target_dialect == TargetDialect.PYSPARK else "bigquery"
    target_sql = transformed.sql(dialect=sqlglot_dialect, pretty=True)
    pyspark_wrapper = (
        _build_pyspark_wrapper(target_sql)
        if target_dialect == TargetDialect.PYSPARK
        else None
    )

    return ConversionResult(
        target_dialect=target_dialect,
        source_hash=parsed.source_hash,
        target_sql=target_sql,
        pyspark_wrapper=pyspark_wrapper,
        deterministic=True,
        is_verified=False,
        unsupported_constructs=[],
        mapping_notes=notes,
        warnings=warnings,
    )
