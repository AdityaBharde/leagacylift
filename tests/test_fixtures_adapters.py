"""Tests for synthetic financial fixtures and SQL execution adapters."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from legacylift.adapters import (
    BigQueryEmulatorAdapter,
    OracleEmulatorAdapter,
    PySparkTargetAdapter,
    ReadOnlyViolationError,
    get_target_adapter,
)
from legacylift.fixtures import (
    FIXTURE_VERSION,
    FinancialQueryFixture,
    create_synthetic_dataset,
    get_financial_fixtures,
)
from legacylift.models import TargetDialect


def test_synthetic_dataset_structure_and_determinism():
    assert FIXTURE_VERSION == "2026.11.04-reconiq-v1"
    ds1 = create_synthetic_dataset(seed=42)
    ds2 = create_synthetic_dataset(seed=42)
    assert ds1 == ds2

    assert set(ds1.keys()) == {"transactions", "ledger", "settlements", "accounts", "totals"}
    assert len(ds1["accounts"]) == 20
    assert {a["account"] for a in ds1["accounts"]} == {f"A{i}" for i in range(20)}
    assert any(a["tier"] is None for a in ds1["accounts"])

    txs = ds1["transactions"]
    assert any(tx["amount"] is None for tx in txs)
    tx_dates = {tx["day"] for tx in txs}
    for boundary in (
        date(2025, 1, 31),
        date(2025, 2, 28),
        date(2025, 3, 31),
        date(2025, 12, 31),
    ):
        assert boundary in tx_dates

    tx_amounts = {tx["amount"] for tx in txs if tx["amount"] is not None}
    assert Decimal("124.12") in tx_amounts
    assert Decimal("0.005") in tx_amounts
    assert Decimal("1000.00") in tx_amounts

    # Ledger has intentional missing/mismatched postings vs transactions
    assert len(ds1["ledger"]) < len(ds1["transactions"])


def test_financial_fixtures_coverage():
    fixtures = get_financial_fixtures()
    assert all(isinstance(f, FinancialQueryFixture) for f in fixtures)

    supported = [f for f in fixtures if f.is_supported]
    unsupported = [f for f in fixtures if not f.is_supported]
    assert len(supported) >= 12
    assert len(unsupported) >= 2

    categories = {f.category for f in supported}
    expected_categories = {
        "aggregation",
        "inner_join",
        "left_join",
        "cte",
        "conditional",
        "window_row_number",
        "window_running_total",
        "window_rank",
        "null_handling",
        "numeric_rounding",
        "date_boundary",
        "having",
    }
    assert expected_categories.issubset(categories)


def test_oracle_emulator_executes_all_supported_fixtures():
    adapter = OracleEmulatorAdapter()
    assert adapter.is_real_oracle is False
    assert "NOT Oracle Database Free" in adapter.engine_label

    dataset = create_synthetic_dataset(seed=42)
    supported = [f for f in get_financial_fixtures() if f.is_supported]

    for fixture in supported:
        result = adapter.execute(fixture.oracle_sql, dataset, parameters=fixture.parameters)
        assert result.error is None, f"{fixture.fixture_id} failed: {result.error}"
        assert result.is_real_oracle is False
        assert result.read_only_enforced is True
        assert result.row_count >= fixture.expected_min_rows, fixture.fixture_id
        if fixture.expected_columns:
            actual_cols = [c.name.lower() for c in result.columns]
            assert actual_cols == [c.lower() for c in fixture.expected_columns], fixture.fixture_id


def test_oracle_emulator_parameters_and_max_rows():
    adapter = OracleEmulatorAdapter()
    dataset = create_synthetic_dataset(seed=42)

    sql = (
        "SELECT id, account, amount FROM transactions "
        "WHERE account = :acct AND NVL(amount, 0) >= :min_amt "
        "ORDER BY id"
    )
    res = adapter.execute(sql, dataset, parameters={"acct": "A0", "min_amt": Decimal("100.00")})
    assert res.error is None
    assert all(r["account"] == "A0" and r["amount"] >= Decimal("100.00") for r in res.rows)

    with pytest.raises(ValueError, match="Missing required query parameter"):
        adapter.execute(sql, dataset, parameters={"acct": "A0"})

    limited = adapter.execute("SELECT id FROM transactions ORDER BY id", dataset, max_rows=5)
    assert limited.error is None
    assert limited.row_count == 5


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DROP TABLE transactions",
        "INSERT INTO accounts VALUES ('A99', 'NA', 'GOLD', TRUE)",
        "UPDATE transactions SET amount = 0",
        "DELETE FROM transactions",
        "CREATE TABLE evil (x INT)",
        "ALTER TABLE transactions ADD COLUMN evil INT",
        "PRAGMA table_info('transactions')",
        "SELECT * FROM transactions; DROP TABLE transactions",
    ],
)
def test_read_only_enforcement_rejects_mutations(bad_sql: str):
    dataset = create_synthetic_dataset(seed=42)
    for adapter in (OracleEmulatorAdapter(), BigQueryEmulatorAdapter(), PySparkTargetAdapter()):
        with pytest.raises(ReadOnlyViolationError):
            adapter.execute(bad_sql, dataset)


def test_bigquery_emulator_and_factory():
    bq = get_target_adapter(TargetDialect.BIGQUERY)
    assert isinstance(bq, BigQueryEmulatorAdapter)
    assert bq.is_real_oracle is False
    assert "NOT Google BigQuery" in bq.engine_label

    dataset = create_synthetic_dataset(seed=42)
    sql = (
        "SELECT DATE_TRUNC(day, MONTH) AS month_start, "
        "COUNT(*) AS cnt, "
        "SUM(IFNULL(amount, 0)) AS total_amt, "
        "SAFE_DIVIDE(SUM(IFNULL(amount, 0)), COUNT(*)) AS avg_amt "
        "FROM transactions "
        "WHERE currency = @curr "
        "GROUP BY DATE_TRUNC(day, MONTH) "
        "ORDER BY month_start"
    )
    res = bq.execute(sql, dataset, parameters={"curr": "USD"})
    assert res.error is None
    assert res.row_count >= 1

    pyspark_adapter = get_target_adapter(TargetDialect.PYSPARK)
    assert isinstance(pyspark_adapter, PySparkTargetAdapter)
    assert pyspark_adapter.is_real_oracle is False
    spark_res = pyspark_adapter.execute("SELECT COUNT(*) AS cnt FROM transactions", dataset)
    # Either succeeds with 1 row or fails gracefully with clear error if Java is unavailable
    if spark_res.error is None:
        assert spark_res.row_count == 1
    else:
        assert "PySpark local execution unavailable or failed" in spark_res.error
