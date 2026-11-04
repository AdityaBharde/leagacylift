"""ReconIQ-compatible synthetic financial dataset and Oracle SQL query fixtures."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import random
from typing import Any

from pydantic import BaseModel, Field

FIXTURE_VERSION = "2026.11.04-reconiq-v1"

_CATEGORIES = ("FEE", "FX", "INTEREST", "SETTLEMENT", "REFUND")
_CURRENCIES = ("USD", "EUR", "GBP")
_REGIONS = ("NA", "EMEA", "APAC")
_TIERS = ("PLATINUM", "GOLD", "SILVER", None)
_BOUNDARY_DATES = (
    date(2025, 1, 31),
    date(2025, 2, 28),
    date(2025, 3, 31),
    date(2025, 12, 31),
)


class FinancialQueryFixture(BaseModel):
    """A representative Oracle SQL reporting query fixture for migration testing."""

    fixture_id: str
    name: str
    description: str
    category: str
    oracle_sql: str
    is_supported: bool = True
    expected_unsupported_reasons: list[str] = Field(default_factory=list)
    parameters: dict[str, Any] = Field(default_factory=dict)
    expected_columns: list[str] = Field(default_factory=list)
    expected_min_rows: int = 0
    tags: list[str] = Field(default_factory=list)


def create_synthetic_dataset(seed: int = 42) -> dict[str, list[dict[str, Any]]]:
    """Generate deterministic ReconIQ-compatible synthetic financial tables."""
    rng = random.Random(seed)

    accounts: list[dict[str, Any]] = []
    for idx in range(20):
        account_id = f"A{idx}"
        accounts.append(
            {
                "account": account_id,
                "region": _REGIONS[idx % len(_REGIONS)],
                "tier": None if idx % 5 == 0 else _TIERS[idx % (len(_TIERS) - 1)],
                "is_active": idx % 7 != 0,
            }
        )

    transactions: list[dict[str, Any]] = []
    # Explicit edge-case seed rows covering boundary dates, NULLs, and exact decimals
    edge_rows = [
        (1, "A0", date(2025, 1, 31), "FEE", "USD", Decimal("124.12")),
        (2, "A1", date(2025, 2, 28), "FX", "EUR", Decimal("0.005")),
        (3, "A2", date(2025, 3, 31), "SETTLEMENT", "GBP", Decimal("1000.00")),
        (4, "A3", date(2025, 12, 31), "INTEREST", "USD", None),
        (5, "A4", date(2025, 1, 31), "REFUND", "USD", Decimal("-45.50")),
        (6, "A5", date(2025, 2, 28), "FEE", "EUR", None),
    ]
    for row_id, account, day, category, currency, amount in edge_rows:
        transactions.append(
            {
                "id": row_id,
                "account": account,
                "day": day,
                "category": category,
                "currency": currency,
                "amount": amount,
            }
        )

    base_day = date(2025, 1, 1)
    for row_id in range(7, 61):
        account = f"A{rng.randint(0, 19)}"
        if row_id % 11 == 0:
            day = _BOUNDARY_DATES[row_id % len(_BOUNDARY_DATES)]
        else:
            day = base_day + timedelta(days=rng.randint(0, 364))
        category = _CATEGORIES[rng.randint(0, len(_CATEGORIES) - 1)]
        currency = _CURRENCIES[rng.randint(0, len(_CURRENCIES) - 1)]
        if row_id % 13 == 0:
            amount: Decimal | None = None
        else:
            cents = rng.randint(50, 250000)
            amount = Decimal(cents) / Decimal("100")
            if row_id % 17 == 0:
                amount = amount + Decimal("0.005")
        transactions.append(
            {
                "id": row_id,
                "account": account,
                "day": day,
                "category": category,
                "currency": currency,
                "amount": amount,
            }
        )

    # Ledger: intentional missing postings (skip every 6th) and mismatched amounts
    ledger: list[dict[str, Any]] = []
    for tx in transactions:
        tx_id = tx["id"]
        if tx_id % 6 == 0:
            continue  # Intentional missing ledger posting
        amt = tx["amount"]
        if amt is not None and tx_id % 9 == 0:
            amt = amt + Decimal("0.01")  # Intentional 1-cent mismatch
        elif tx_id % 15 == 0:
            amt = None
        ledger.append(
            {
                "id": tx_id,
                "account": tx["account"],
                "day": tx["day"],
                "category": tx["category"],
                "currency": tx["currency"],
                "amount": amt,
            }
        )

    # Settlements: subset of transactions with settlement-level adjustments
    settlements: list[dict[str, Any]] = []
    for tx in transactions:
        if tx["id"] % 2 == 0:
            amt = tx["amount"]
            if amt is not None and tx["id"] % 8 == 0:
                amt = (amt * Decimal("0.99")).quantize(Decimal("0.01"))
            settlements.append(
                {
                    "id": tx["id"],
                    "account": tx["account"],
                    "day": tx["day"],
                    "category": tx["category"],
                    "currency": tx["currency"],
                    "amount": amt,
                }
            )

    # Totals: batch-level summary rows
    grouped: dict[tuple[date, str, str], list[Decimal]] = {}
    for tx in transactions:
        key = (tx["day"], tx["category"], tx["currency"])
        grouped.setdefault(key, [])
        if tx["amount"] is not None:
            grouped[key].append(tx["amount"])

    totals: list[dict[str, Any]] = []
    for idx, ((day, category, currency), amounts) in enumerate(sorted(grouped.items()), start=1):
        totals.append(
            {
                "batch": f"BATCH-{idx:04d}",
                "rev": 1 if idx % 5 != 0 else 2,
                "day": day,
                "category": category,
                "currency": currency,
                "records": len(amounts),
                "balance": sum(amounts, Decimal("0.00")),
            }
        )

    return {
        "transactions": transactions,
        "ledger": ledger,
        "settlements": settlements,
        "accounts": accounts,
        "totals": totals,
    }


def get_financial_fixtures() -> list[FinancialQueryFixture]:
    """Return 12+ representative Oracle SQL reporting queries plus unsupported cases."""
    return [
        FinancialQueryFixture(
            fixture_id="Q01_SIMPLE_AGG",
            name="Simple Category & Currency Aggregation",
            description="Aggregate transaction totals and counts by category and currency.",
            category="aggregation",
            oracle_sql=(
                "SELECT category, currency, COUNT(*) AS tx_count, "
                "SUM(NVL(amount, 0)) AS total_amount "
                "FROM transactions "
                "GROUP BY category, currency "
                "ORDER BY category, currency"
            ),
            expected_columns=["category", "currency", "tx_count", "total_amount"],
            expected_min_rows=5,
            tags=["aggregation", "nvl"],
        ),
        FinancialQueryFixture(
            fixture_id="Q02_INNER_JOIN_ACCOUNTS",
            name="Transactions Inner Join Accounts",
            description="Join active accounts with transactions to summarize regional volume.",
            category="inner_join",
            oracle_sql=(
                "SELECT a.region, t.currency, COUNT(*) AS tx_count, "
                "SUM(t.amount) AS gross_amount "
                "FROM transactions t "
                "INNER JOIN accounts a ON t.account = a.account "
                "WHERE a.is_active = TRUE "
                "GROUP BY a.region, t.currency "
                "ORDER BY a.region, t.currency"
            ),
            expected_columns=["region", "currency", "tx_count", "gross_amount"],
            expected_min_rows=3,
            tags=["join", "inner_join"],
        ),
        FinancialQueryFixture(
            fixture_id="Q03_LEFT_JOIN_LEDGER",
            name="Transactions Left Join Ledger Variance",
            description="Detect missing or mismatched ledger postings using LEFT JOIN and NVL.",
            category="left_join",
            oracle_sql=(
                "SELECT t.id, t.account, t.currency, "
                "NVL(t.amount, 0) AS tx_amount, "
                "NVL(l.amount, 0) AS ledger_amount, "
                "NVL(t.amount, 0) - NVL(l.amount, 0) AS variance "
                "FROM transactions t "
                "LEFT JOIN ledger l ON t.id = l.id "
                "ORDER BY t.id"
            ),
            expected_columns=[
                "id",
                "account",
                "currency",
                "tx_amount",
                "ledger_amount",
                "variance",
            ],
            expected_min_rows=50,
            tags=["join", "left_join", "nvl", "reconciliation"],
        ),
        FinancialQueryFixture(
            fixture_id="Q04_MULTI_TABLE_CTE",
            name="Multi-Table CTE Reconciliation Summary",
            description="Summarize transactions, ledger, and settlements per account using CTEs.",
            category="cte",
            oracle_sql=(
                "WITH tx_sum AS ("
                "  SELECT account, SUM(NVL(amount, 0)) AS tx_total "
                "  FROM transactions GROUP BY account"
                "), "
                "ldg_sum AS ("
                "  SELECT account, SUM(NVL(amount, 0)) AS ldg_total "
                "  FROM ledger GROUP BY account"
                "), "
                "stl_sum AS ("
                "  SELECT account, SUM(NVL(amount, 0)) AS stl_total "
                "  FROM settlements GROUP BY account"
                ") "
                "SELECT a.account, a.region, "
                "NVL(tx.tx_total, 0) AS tx_total, "
                "NVL(lg.ldg_total, 0) AS ldg_total, "
                "NVL(st.stl_total, 0) AS stl_total "
                "FROM accounts a "
                "LEFT JOIN tx_sum tx ON a.account = tx.account "
                "LEFT JOIN ldg_sum lg ON a.account = lg.account "
                "LEFT JOIN stl_sum st ON a.account = st.account "
                "ORDER BY a.account"
            ),
            expected_columns=["account", "region", "tx_total", "ldg_total", "stl_total"],
            expected_min_rows=20,
            tags=["cte", "with", "multi_table"],
        ),
        FinancialQueryFixture(
            fixture_id="Q05_CASE_DECODE_BUCKETS",
            name="CASE WHEN and DECODE Risk Classification",
            description="Classify transactions into amount buckets and region codes using CASE and DECODE.",
            category="conditional",
            oracle_sql=(
                "SELECT t.id, t.account, "
                "DECODE(a.region, 'NA', 'North America', 'EMEA', 'Europe/MEA', 'Asia-Pacific') AS region_label, "
                "CASE "
                "  WHEN t.amount IS NULL THEN 'MISSING_AMOUNT' "
                "  WHEN t.amount < 0 THEN 'REVERSAL' "
                "  WHEN t.amount >= 1000 THEN 'HIGH_VALUE' "
                "  ELSE 'STANDARD' "
                "END AS risk_bucket "
                "FROM transactions t "
                "INNER JOIN accounts a ON t.account = a.account "
                "ORDER BY t.id"
            ),
            expected_columns=["id", "account", "region_label", "risk_bucket"],
            expected_min_rows=50,
            tags=["case", "decode"],
        ),
        FinancialQueryFixture(
            fixture_id="Q06_WINDOW_ROW_NUMBER",
            name="Top Transactions Per Account via ROW_NUMBER",
            description="Rank non-null transactions per account descending by amount.",
            category="window_row_number",
            oracle_sql=(
                "SELECT id, account, day, amount, "
                "ROW_NUMBER() OVER (PARTITION BY account ORDER BY amount DESC, id ASC) AS rn "
                "FROM transactions "
                "WHERE amount IS NOT NULL "
                "ORDER BY account, rn"
            ),
            expected_columns=["id", "account", "day", "amount", "rn"],
            expected_min_rows=40,
            tags=["window", "row_number"],
        ),
        FinancialQueryFixture(
            fixture_id="Q07_WINDOW_RUNNING_TOTAL",
            name="Account Running Total Over Time",
            description="Compute cumulative amount per account ordered by day and id.",
            category="window_running_total",
            oracle_sql=(
                "SELECT id, account, day, NVL(amount, 0) AS amt, "
                "SUM(NVL(amount, 0)) OVER (PARTITION BY account ORDER BY day, id) AS running_total "
                "FROM transactions "
                "ORDER BY account, day, id"
            ),
            expected_columns=["id", "account", "day", "amt", "running_total"],
            expected_min_rows=50,
            tags=["window", "running_total"],
        ),
        FinancialQueryFixture(
            fixture_id="Q08_WINDOW_RANK_DENSE_RANK",
            name="Category Volume Ranking via RANK and DENSE_RANK",
            description="Rank categories by total transaction volume.",
            category="window_rank",
            oracle_sql=(
                "SELECT category, SUM(NVL(amount, 0)) AS total_vol, "
                "RANK() OVER (ORDER BY SUM(NVL(amount, 0)) DESC) AS vol_rank, "
                "DENSE_RANK() OVER (ORDER BY SUM(NVL(amount, 0)) DESC) AS vol_dense_rank "
                "FROM transactions "
                "GROUP BY category "
                "ORDER BY vol_rank, category"
            ),
            expected_columns=["category", "total_vol", "vol_rank", "vol_dense_rank"],
            expected_min_rows=5,
            tags=["window", "rank", "dense_rank"],
        ),
        FinancialQueryFixture(
            fixture_id="Q09_NULL_HANDLING",
            name="NULL Handling with NVL, NVL2, COALESCE, and COUNT",
            description="Compare COUNT(*) vs COUNT(amount) and normalize NULL tiers/amounts.",
            category="null_handling",
            oracle_sql=(
                "SELECT a.account, "
                "COALESCE(a.tier, 'UNASSIGNED') AS tier_label, "
                "COUNT(*) AS total_rows, "
                "COUNT(t.amount) AS non_null_rows, "
                "SUM(NVL2(t.amount, t.amount, 0)) AS safe_sum "
                "FROM accounts a "
                "LEFT JOIN transactions t ON a.account = t.account "
                "GROUP BY a.account, COALESCE(a.tier, 'UNASSIGNED') "
                "ORDER BY a.account"
            ),
            expected_columns=[
                "account",
                "tier_label",
                "total_rows",
                "non_null_rows",
                "safe_sum",
            ],
            expected_min_rows=20,
            tags=["null", "nvl", "nvl2", "coalesce"],
        ),
        FinancialQueryFixture(
            fixture_id="Q10_NUMERIC_ROUND_TRUNC_MOD",
            name="Numeric Rounding, Truncation, and Modulo",
            description="Apply ROUND, TRUNC, and MOD on transaction amounts and IDs.",
            category="numeric_rounding",
            oracle_sql=(
                "SELECT id, amount, "
                "ROUND(amount, 2) AS rounded_2, "
                "TRUNC(amount, 1) AS trunc_1, "
                "MOD(id, 5) AS bucket_mod "
                "FROM transactions "
                "WHERE amount IS NOT NULL "
                "ORDER BY id"
            ),
            expected_columns=["id", "amount", "rounded_2", "trunc_1", "bucket_mod"],
            expected_min_rows=40,
            tags=["numeric", "round", "trunc", "mod"],
        ),
        FinancialQueryFixture(
            fixture_id="Q11_DATE_BOUNDARY_REPORTING",
            name="Date Boundary Monthly Reporting",
            description="Group by month start using TRUNC(day, 'MM'), ADD_MONTHS, and EXTRACT.",
            category="date_boundary",
            oracle_sql=(
                "SELECT TRUNC(day, 'MM') AS month_start, "
                "ADD_MONTHS(TRUNC(day, 'MM'), 1) AS next_month_start, "
                "EXTRACT(YEAR FROM day) AS tx_year, "
                "COUNT(*) AS tx_count, "
                "SUM(NVL(amount, 0)) AS monthly_total "
                "FROM transactions "
                "GROUP BY TRUNC(day, 'MM'), ADD_MONTHS(TRUNC(day, 'MM'), 1), EXTRACT(YEAR FROM day) "
                "ORDER BY month_start"
            ),
            expected_columns=[
                "month_start",
                "next_month_start",
                "tx_year",
                "tx_count",
                "monthly_total",
            ],
            expected_min_rows=4,
            tags=["date", "trunc", "add_months", "extract"],
        ),
        FinancialQueryFixture(
            fixture_id="Q12_HAVING_HIGH_VALUE_ACCOUNTS",
            name="High-Value Accounts with HAVING and ROUND(AVG)",
            description="Filter accounts exceeding average threshold using HAVING and ROUND(AVG).",
            category="having",
            oracle_sql=(
                "SELECT account, COUNT(*) AS tx_count, "
                "ROUND(AVG(amount), 2) AS avg_amount, "
                "SUM(amount) AS total_amount "
                "FROM transactions "
                "WHERE amount IS NOT NULL "
                "GROUP BY account "
                "HAVING SUM(amount) > 500 "
                "ORDER BY total_amount DESC, account"
            ),
            expected_columns=["account", "tx_count", "avg_amount", "total_amount"],
            expected_min_rows=1,
            tags=["having", "avg", "round"],
        ),
        # Unsupported / negative test fixtures
        FinancialQueryFixture(
            fixture_id="U01_CONNECT_BY_HIERARCHY",
            name="Unsupported CONNECT BY Hierarchical Query",
            description="Oracle hierarchical CONNECT BY PRIOR query that must be flagged.",
            category="unsupported",
            oracle_sql=(
                "SELECT account, region, LEVEL AS depth "
                "FROM accounts "
                "START WITH tier = 'PLATINUM' "
                "CONNECT BY PRIOR account = region"
            ),
            is_supported=False,
            expected_unsupported_reasons=["CONNECT BY", "START WITH"],
            tags=["unsupported", "connect_by"],
        ),
        FinancialQueryFixture(
            fixture_id="U02_LEGACY_PLUS_OUTER_JOIN",
            name="Unsupported Oracle (+) Outer Join Syntax",
            description="Legacy Oracle (+) outer join operator that must be flagged.",
            category="unsupported",
            oracle_sql=(
                "SELECT t.id, t.account, l.amount "
                "FROM transactions t, ledger l "
                "WHERE t.id = l.id(+)"
            ),
            is_supported=False,
            expected_unsupported_reasons=["(+)"],
            tags=["unsupported", "outer_join_plus"],
        ),
        FinancialQueryFixture(
            fixture_id="U03_PLSQL_BLOCK",
            name="Unsupported PL/SQL Anonymous Block",
            description="Procedural PL/SQL block with DBMS_OUTPUT that must be flagged.",
            category="unsupported",
            oracle_sql=(
                "DECLARE v_cnt NUMBER; "
                "BEGIN "
                "  SELECT COUNT(*) INTO v_cnt FROM transactions; "
                "  DBMS_OUTPUT.PUT_LINE(v_cnt); "
                "END;"
            ),
            is_supported=False,
            expected_unsupported_reasons=["PL/SQL", "DBMS_OUTPUT"],
            tags=["unsupported", "plsql"],
        ),
    ]
