"""Tests for financial parity validation (including deliberate failure cases)."""

from __future__ import annotations

from decimal import Decimal

from legacylift.adapters import BigQueryEmulatorAdapter, OracleEmulatorAdapter
from legacylift.fixtures import create_synthetic_dataset
from legacylift.models import ColumnSchema, ExecutionResult, RoundingRule
from legacylift.parity import validate_parity


def _make_result(
    rows: list[dict],
    columns: list[tuple[str, str]] | None = None,
    adapter_name: str = "test_adapter",
    error: str | None = None,
) -> ExecutionResult:
    cols = [
        ColumnSchema(name=name, data_type=dtype, nullable=True)
        for name, dtype in (columns or [])
    ]
    return ExecutionResult(
        adapter_name=adapter_name,
        is_real_oracle=False,
        engine_label="Test Engine",
        columns=cols,
        rows=rows,
        row_count=len(rows),
        error=error,
    )


def test_parity_passes_on_equivalent_results_and_different_row_order():
    src = _make_result(
        rows=[
            {"category": "FEE", "total": Decimal("124.12"), "note": None},
            {"category": "FX", "total": Decimal("0.0050"), "note": "ok"},
        ],
        columns=[("category", "VARCHAR"), ("total", "DECIMAL(18,4)"), ("note", "VARCHAR")],
        adapter_name="oracle_emulator",
    )
    tgt = _make_result(
        rows=[
            {"category": "FX", "total": Decimal("0.005"), "note": "ok"},
            {"category": "FEE", "total": Decimal("124.1200"), "note": None},
        ],
        columns=[("category", "STRING"), ("total", "NUMERIC"), ("note", "STRING")],
        adapter_name="bigquery_emulator",
    )

    report = validate_parity(src, tgt)
    assert report.passed is True
    assert report.schema_match is True
    assert report.row_count_match is True
    assert report.multiset_match is True
    assert report.null_count_match is True
    assert report.aggregate_match is True
    assert len(report.checks) == 5
    assert all(c.passed for c in report.checks)


def test_parity_deliberately_rejects_off_by_one_cent_rounding_error():
    src = _make_result(
        rows=[{"account": "A0", "amount": Decimal("124.12")}],
        columns=[("account", "VARCHAR"), ("amount", "DECIMAL(18,2)")],
    )
    tgt = _make_result(
        rows=[{"account": "A0", "amount": Decimal("124.13")}],
        columns=[("account", "STRING"), ("amount", "NUMERIC")],
    )

    report = validate_parity(src, tgt)
    assert report.passed is False
    assert report.aggregate_match is False
    assert report.multiset_match is False
    assert "amount" in report.aggregate_diffs
    assert report.aggregate_diffs["amount"]["diff"] == "0.01"


def test_parity_deliberately_rejects_missing_null_handling():
    src = _make_result(
        rows=[
            {"account": "A0", "amount": Decimal("100.00")},
            {"account": "A1", "amount": None},
        ],
        columns=[("account", "VARCHAR"), ("amount", "DECIMAL(18,2)")],
    )
    tgt = _make_result(
        rows=[
            {"account": "A0", "amount": Decimal("100.00")},
            {"account": "A1", "amount": Decimal("0.00")},
        ],
        columns=[("account", "STRING"), ("amount", "NUMERIC")],
    )

    report = validate_parity(src, tgt)
    assert report.passed is False
    assert report.null_count_match is False
    assert report.null_count_diffs["amount"] == {"source": 1, "target": 0}
    assert report.aggregate_match is True  # Sum is still 100.00, but NULL check catches it!


def test_parity_rejects_row_count_and_schema_mismatches():
    src = _make_result(
        rows=[{"account": "A0", "amount": Decimal("50.00")}],
        columns=[("account", "VARCHAR"), ("amount", "DECIMAL(18,2)")],
    )
    tgt = _make_result(
        rows=[
            {"account": "A0", "amount": Decimal("50.00")},
            {"account": "A1", "amount": Decimal("25.00")},
        ],
        columns=[("account", "VARCHAR"), ("amount", "VARCHAR")],
    )

    report = validate_parity(src, tgt)
    assert report.passed is False
    assert report.schema_match is False
    assert report.row_count_match is False
    assert report.multiset_match is False
    assert len(report.extra_in_target) == 1


def test_parity_rejects_execution_errors():
    src = _make_result(rows=[], error="timeout")
    tgt = _make_result(rows=[])

    report = validate_parity(src, tgt)
    assert report.passed is False
    assert "execution error" in report.summary.lower()


def test_parity_respects_approved_rounding_rule():
    src = _make_result(
        rows=[{"account": "A0", "amount": Decimal("124.125")}],
        columns=[("account", "VARCHAR"), ("amount", "DECIMAL(18,3)")],
    )
    tgt = _make_result(
        rows=[{"account": "A0", "amount": Decimal("124.13")}],
        columns=[("account", "STRING"), ("amount", "NUMERIC")],
    )

    # Strict without rounding rule fails
    strict_report = validate_parity(src, tgt)
    assert strict_report.passed is False

    # With approved HALF_UP rounding rule to 2 decimal places, passes
    rule = RoundingRule(column="amount", scale=2, mode="HALF_UP")
    approved_report = validate_parity(src, tgt, rounding_rules=[rule])
    assert approved_report.passed is True
    assert approved_report.rounding_rules_applied == [rule]


def test_end_to_end_oracle_vs_bigquery_emulator_parity():
    dataset = create_synthetic_dataset(seed=42)
    oracle = OracleEmulatorAdapter()
    bq = BigQueryEmulatorAdapter()

    oracle_sql = (
        "SELECT category, currency, COUNT(*) AS tx_count, "
        "SUM(NVL(amount, 0)) AS total_amount "
        "FROM transactions "
        "GROUP BY category, currency "
        "ORDER BY category, currency"
    )
    bq_sql = (
        "SELECT category, currency, COUNT(*) AS tx_count, "
        "SUM(IFNULL(amount, 0)) AS total_amount "
        "FROM transactions "
        "GROUP BY category, currency "
        "ORDER BY category, currency"
    )

    src_res = oracle.execute(oracle_sql, dataset)
    tgt_res = bq.execute(bq_sql, dataset)
    report = validate_parity(src_res, tgt_res)
    assert report.passed is True
