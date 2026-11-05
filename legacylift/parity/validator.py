"""Parity validation engine for LegacyLift AI."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP
from typing import Any

from legacylift.models import (
    ColumnSchema,
    ExecutionResult,
    ParityCheckDetail,
    ParityReport,
    RoundingRule,
)

_NUMERIC_TYPE_TOKENS = (
    "INT",
    "BIGINT",
    "SMALLINT",
    "TINYINT",
    "DECIMAL",
    "NUMERIC",
    "NUMBER",
    "FLOAT",
    "DOUBLE",
    "REAL",
    "BIGNUMERIC",
    "HUGEINT",
)
_STRING_TYPE_TOKENS = ("CHAR", "VARCHAR", "TEXT", "STRING", "CLOB")
_TEMPORAL_TYPE_TOKENS = ("DATE", "TIME", "TIMESTAMP", "DATETIME")
_BOOL_TYPE_TOKENS = ("BOOL", "BOOLEAN")


def _type_family(data_type: str) -> str:
    upper = data_type.upper()
    for token in _BOOL_TYPE_TOKENS:
        if token in upper:
            return "boolean"
    for token in _TEMPORAL_TYPE_TOKENS:
        if token in upper:
            return "temporal"
    for token in _NUMERIC_TYPE_TOKENS:
        if token in upper:
            return "numeric"
    for token in _STRING_TYPE_TOKENS:
        if token in upper:
            return "string"
    return upper


def _to_decimal(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        return val
    if isinstance(val, bool):
        return Decimal(int(val))
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        return Decimal(str(val))
    return Decimal(str(val))


def _apply_rounding(val: Decimal, rule: RoundingRule | None) -> Decimal:
    if rule is None:
        return val
    quant = Decimal(10) ** (-rule.scale)
    rounding_mode = ROUND_HALF_UP if rule.mode == "HALF_UP" else ROUND_HALF_EVEN
    return val.quantize(quant, rounding=rounding_mode)


def _normalize_cell(val: Any, rule: RoundingRule | None = None) -> Any:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    if isinstance(val, (Decimal, int, float)):
        dec = _to_decimal(val)
        return _apply_rounding(dec, rule)
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, date):
        return val.isoformat()
    return str(val)


def _canonical_row_key(
    row: dict[str, Any],
    ordered_cols: list[str],
    rules_by_col: dict[str, RoundingRule],
) -> tuple[Any, ...]:
    lowered = {k.lower(): v for k, v in row.items()}
    return tuple(
        _normalize_cell(lowered.get(col), rules_by_col.get(col))
        for col in ordered_cols
    )


def _check_schema(
    src_cols: list[ColumnSchema],
    tgt_cols: list[ColumnSchema],
) -> tuple[bool, str]:
    if len(src_cols) != len(tgt_cols):
        return False, f"Column count mismatch: source={len(src_cols)}, target={len(tgt_cols)}"
    mismatches: list[str] = []
    for s_col, t_col in zip(src_cols, tgt_cols):
        if s_col.name.lower() != t_col.name.lower():
            mismatches.append(f"name '{s_col.name}' != '{t_col.name}'")
            continue
        s_fam = _type_family(s_col.data_type)
        t_fam = _type_family(t_col.data_type)
        if s_fam != t_fam:
            mismatches.append(
                f"type '{s_col.name}': {s_col.data_type} ({s_fam}) != {t_col.data_type} ({t_fam})"
            )
    if mismatches:
        return False, "; ".join(mismatches)
    return True, f"All {len(src_cols)} columns and type families match."


def _detect_numeric_columns(
    source_result: ExecutionResult,
    target_result: ExecutionResult,
    explicit_columns: list[str] | None,
) -> list[str]:
    if explicit_columns is not None:
        return [c.lower() for c in explicit_columns]

    numeric_cols: list[str] = []
    seen: set[str] = set()
    for col in source_result.columns:
        cname = col.name.lower()
        if cname not in seen and _type_family(col.data_type) == "numeric":
            numeric_cols.append(cname)
            seen.add(cname)
    if not numeric_cols and source_result.rows:
        for k, v in source_result.rows[0].items():
            cname = k.lower()
            if cname not in seen and isinstance(v, (Decimal, int, float)) and not isinstance(v, bool):
                numeric_cols.append(cname)
                seen.add(cname)
    for col in target_result.columns:
        cname = col.name.lower()
        if cname not in seen and _type_family(col.data_type) == "numeric":
            numeric_cols.append(cname)
            seen.add(cname)
    return numeric_cols


def validate_parity(
    source_result: ExecutionResult,
    target_result: ExecutionResult,
    rounding_rules: list[RoundingRule] | None = None,
    numeric_columns: list[str] | None = None,
) -> ParityReport:
    """Compare source and target ExecutionResults across schema, rows, NULLs, and aggregates."""
    applied_rules = list(rounding_rules or [])
    rules_by_col = {r.column.lower(): r for r in applied_rules}

    if source_result.error or target_result.error:
        err_details = (
            f"source_error={source_result.error!r}, target_error={target_result.error!r}"
        )
        checks = [
            ParityCheckDetail(
                check_name="execution_error_free",
                passed=False,
                details=err_details,
                source_value=source_result.error,
                target_value=target_result.error,
            )
        ]
        return ParityReport(
            passed=False,
            schema_match=False,
            row_count_match=False,
            multiset_match=False,
            null_count_match=False,
            aggregate_match=False,
            source_row_count=source_result.row_count,
            target_row_count=target_result.row_count,
            rounding_rules_applied=applied_rules,
            checks=checks,
            summary=f"Parity failed due to execution error: {err_details}",
        )

    # 1. Schema check
    schema_match, schema_msg = _check_schema(source_result.columns, target_result.columns)

    # 2. Row count check
    src_count = len(source_result.rows)
    tgt_count = len(target_result.rows)
    row_count_match = (
        source_result.row_count == target_result.row_count and src_count == tgt_count
    )
    row_count_msg = f"source_rows={src_count}, target_rows={tgt_count}"

    # Determine canonical column list for row/null comparison
    if source_result.columns:
        ordered_cols = [c.name.lower() for c in source_result.columns]
    elif source_result.rows:
        ordered_cols = [k.lower() for k in source_result.rows[0].keys()]
    elif target_result.columns:
        ordered_cols = [c.name.lower() for c in target_result.columns]
    elif target_result.rows:
        ordered_cols = [k.lower() for k in target_result.rows[0].keys()]
    else:
        ordered_cols = []

    # 3. Multiset row diff
    src_counter: Counter[tuple[Any, ...]] = Counter()
    src_repr: dict[tuple[Any, ...], dict[str, Any]] = {}
    for r in source_result.rows:
        key = _canonical_row_key(r, ordered_cols, rules_by_col)
        src_counter[key] += 1
        src_repr.setdefault(key, r)

    tgt_counter: Counter[tuple[Any, ...]] = Counter()
    tgt_repr: dict[tuple[Any, ...], dict[str, Any]] = {}
    for r in target_result.rows:
        key = _canonical_row_key(r, ordered_cols, rules_by_col)
        tgt_counter[key] += 1
        tgt_repr.setdefault(key, r)

    missing_in_target: list[dict[str, Any]] = []
    for key, count in (src_counter - tgt_counter).items():
        for _ in range(count):
            missing_in_target.append(src_repr[key])

    extra_in_target: list[dict[str, Any]] = []
    for key, count in (tgt_counter - src_counter).items():
        for _ in range(count):
            extra_in_target.append(tgt_repr[key])

    multiset_match = len(missing_in_target) == 0 and len(extra_in_target) == 0
    multiset_msg = (
        "All rows match as a multiset."
        if multiset_match
        else f"missing_in_target={len(missing_in_target)}, extra_in_target={len(extra_in_target)}"
    )

    # 4. Per-column NULL counts
    all_cols_for_null = list(
        dict.fromkeys(
            ordered_cols
            + [c.name.lower() for c in target_result.columns]
        )
    )
    null_count_diffs: dict[str, dict[str, int]] = {}
    for col in all_cols_for_null:
        src_nulls = sum(
            1
            for r in source_result.rows
            if {k.lower(): v for k, v in r.items()}.get(col) is None
        )
        tgt_nulls = sum(
            1
            for r in target_result.rows
            if {k.lower(): v for k, v in r.items()}.get(col) is None
        )
        if src_nulls != tgt_nulls:
            null_count_diffs[col] = {"source": src_nulls, "target": tgt_nulls}
    null_count_match = len(null_count_diffs) == 0
    null_msg = (
        "All column NULL counts match."
        if null_count_match
        else f"NULL count mismatches in columns: {list(null_count_diffs.keys())}"
    )

    # 5. Exact Decimal aggregate comparison
    num_cols = _detect_numeric_columns(source_result, target_result, numeric_columns)
    aggregate_diffs: dict[str, dict[str, str]] = {}
    for col in num_cols:
        rule = rules_by_col.get(col)
        src_sum = Decimal("0")
        for r in source_result.rows:
            val = {k.lower(): v for k, v in r.items()}.get(col)
            if val is not None:
                src_sum += _to_decimal(val)
        tgt_sum = Decimal("0")
        for r in target_result.rows:
            val = {k.lower(): v for k, v in r.items()}.get(col)
            if val is not None:
                tgt_sum += _to_decimal(val)

        src_cmp = _apply_rounding(src_sum, rule)
        tgt_cmp = _apply_rounding(tgt_sum, rule)
        if src_cmp != tgt_cmp:
            aggregate_diffs[col] = {
                "source": str(src_cmp),
                "target": str(tgt_cmp),
                "diff": str(tgt_cmp - src_cmp),
            }
    aggregate_match = len(aggregate_diffs) == 0
    agg_msg = (
        f"Exact Decimal sums match across {len(num_cols)} numeric column(s)."
        if aggregate_match
        else f"Aggregate sum mismatches in columns: {list(aggregate_diffs.keys())}"
    )

    checks = [
        ParityCheckDetail(
            check_name="schema_match",
            passed=schema_match,
            details=schema_msg,
            source_value=[c.name for c in source_result.columns],
            target_value=[c.name for c in target_result.columns],
        ),
        ParityCheckDetail(
            check_name="row_count_match",
            passed=row_count_match,
            details=row_count_msg,
            source_value=src_count,
            target_value=tgt_count,
        ),
        ParityCheckDetail(
            check_name="multiset_match",
            passed=multiset_match,
            details=multiset_msg,
            source_value=len(missing_in_target),
            target_value=len(extra_in_target),
        ),
        ParityCheckDetail(
            check_name="null_count_match",
            passed=null_count_match,
            details=null_msg,
            source_value=0 if null_count_match else null_count_diffs,
            target_value=0 if null_count_match else null_count_diffs,
        ),
        ParityCheckDetail(
            check_name="aggregate_match",
            passed=aggregate_match,
            details=agg_msg,
            source_value=0 if aggregate_match else aggregate_diffs,
            target_value=0 if aggregate_match else aggregate_diffs,
        ),
    ]

    passed = all(
        [schema_match, row_count_match, multiset_match, null_count_match, aggregate_match]
    )
    summary = (
        "PARITY PASSED: all 5 checks succeeded."
        if passed
        else "PARITY FAILED: " + "; ".join(c.check_name for c in checks if not c.passed)
    )

    return ParityReport(
        passed=passed,
        schema_match=schema_match,
        row_count_match=row_count_match,
        multiset_match=multiset_match,
        null_count_match=null_count_match,
        aggregate_match=aggregate_match,
        source_row_count=src_count,
        target_row_count=tgt_count,
        missing_in_target=missing_in_target,
        extra_in_target=extra_in_target,
        null_count_diffs=null_count_diffs,
        aggregate_diffs=aggregate_diffs,
        rounding_rules_applied=applied_rules,
        checks=checks,
        summary=summary,
    )
