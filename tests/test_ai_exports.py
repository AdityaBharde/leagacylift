"""Unit tests for AIProposer and reproducible migration bundle exports."""

from __future__ import annotations

import json
from pathlib import Path

from legacylift.ai import AIProposer
from legacylift.exports import export_migration_bundle
from legacylift.models import (
    ConversionMappingNote,
    ConversionResult,
    MigrationRecord,
    MigrationState,
    ParityCheckDetail,
    ParityReport,
    ParseResult,
    TargetDialect,
    UnsupportedConstruct,
)


def test_ai_proposer_offline_connect_by_always_unverified():
    proposer = AIProposer()
    assert proposer.is_offline is True

    parse_res = ParseResult(
        source_hash="hash-123",
        statement_count=1,
        statement_types=["SELECT"],
        tables=["accounts"],
        unsupported_constructs=[
            UnsupportedConstruct(
                code="ORACLE_CONNECT_BY",
                description="Hierarchical CONNECT BY query requires recursive CTE rewrite.",
                severity="error",
            )
        ],
        is_supported=False,
    )
    proposal = proposer.propose(
        migration_id="mig-ai-1",
        source_sql=(
            "SELECT account_id, parent_account_id, account_name, LEVEL "
            "FROM accounts START WITH parent_account_id IS NULL "
            "CONNECT BY PRIOR account_id = parent_account_id"
        ),
        target_dialect=TargetDialect.BIGQUERY,
        parse_result=parse_res,
    )

    assert proposal.migration_id == "mig-ai-1"
    assert proposal.unverified is True
    assert proposal.model_name == "legacylift-offline-proposer"
    assert proposal.model_version == "1.0-deterministic"
    assert "WITH RECURSIVE" in proposal.proposed_sql
    assert "ORACLE_CONNECT_BY" in proposal.prompt
    assert len(proposal.assumptions) >= 2
    assert json.loads(proposal.raw_output)["mode"] == "offline_deterministic"


def test_ai_proposer_offline_pivot_and_guidance():
    proposer = AIProposer()
    proposal = proposer.propose(
        migration_id="mig-ai-2",
        source_sql="SELECT * FROM transactions PIVOT (SUM(amount) FOR txn_type IN ('CREDIT', 'DEBIT'))",
        target_dialect=TargetDialect.PYSPARK,
        guidance="Use COALESCE for NULL amounts",
    )

    assert proposal.unverified is True
    assert "SUM(CASE WHEN" in proposal.proposed_sql
    assert any("COALESCE" in a for a in proposal.assumptions)


def test_export_migration_bundle_completeness(tmp_path: Path):
    proposer = AIProposer()
    proposal = proposer.propose(
        migration_id="mig-exp-1",
        source_sql="SELECT account_id, NVL(balance, 0) FROM accounts",
        target_dialect=TargetDialect.BIGQUERY,
    )
    proposal.unverified = False  # Simulate post-parity + post-review verification

    record = MigrationRecord(
        migration_id="mig-exp-1",
        name="account_balances",
        source_sql="SELECT account_id, NVL(balance, 0) FROM accounts",
        source_hash="src-sha256-abc",
        source_version=1,
        target_dialect=TargetDialect.BIGQUERY,
        target_sql="SELECT account_id, COALESCE(balance, 0) AS balance FROM accounts",
        target_version=2,
        state=MigrationState.APPROVED,
        parse_result=ParseResult(
            source_hash="src-sha256-abc",
            statement_count=1,
            statement_types=["SELECT"],
            tables=["accounts"],
            functions=["NVL"],
            is_supported=True,
        ),
        conversion_result=ConversionResult(
            target_dialect=TargetDialect.BIGQUERY,
            source_hash="src-sha256-abc",
            target_sql="SELECT account_id, COALESCE(balance, 0) AS balance FROM accounts",
            deterministic=True,
            is_verified=True,
            mapping_notes=[
                ConversionMappingNote(
                    source_construct="NVL(a, b)",
                    target_construct="COALESCE(a, b)",
                    category="null",
                    notes="Standard SQL null coalescing",
                )
            ],
        ),
        parity_report=ParityReport(
            passed=True,
            schema_match=True,
            row_count_match=True,
            multiset_match=True,
            null_count_match=True,
            aggregate_match=True,
            source_row_count=10,
            target_row_count=10,
            checks=[
                ParityCheckDetail(
                    check_name="row_count",
                    passed=True,
                    details="10 == 10",
                )
            ],
            summary="All parity checks passed.",
        ),
        ai_proposals=[proposal],
        human_reviewed=True,
        reviewer="alice",
        review_notes="Verified against synthetic financial dataset.",
    )

    out_dir = tmp_path / "bundle"
    files = export_migration_bundle(
        record=record,
        output_dir=out_dir,
        benchmark_info={
            "fixture_version": "2026.12.1",
            "timings_ms": {"source": 4.2, "target": 3.1},
        },
    )

    expected_keys = {
        "target.sql",
        "compatibility_report.json",
        "change_summary.md",
        "parity_report.json",
        "benchmark_log.json",
    }
    assert set(files.keys()) == expected_keys
    for fname in expected_keys:
        assert (out_dir / fname).exists()

    target_sql_text = (out_dir / "target.sql").read_text(encoding="utf-8")
    assert "COALESCE(balance, 0)" in target_sql_text
    assert "Verified: True" in target_sql_text

    compat = json.loads((out_dir / "compatibility_report.json").read_text(encoding="utf-8"))
    assert compat["migration_id"] == "mig-exp-1"
    assert compat["human_reviewed"] is True
    assert compat["reviewer"] == "alice"

    summary_md = (out_dir / "change_summary.md").read_text(encoding="utf-8")
    assert "NVL(a, b)" in summary_md
    assert "All parity checks passed." in summary_md

    parity = json.loads((out_dir / "parity_report.json").read_text(encoding="utf-8"))
    assert parity["passed"] is True

    bench = json.loads((out_dir / "benchmark_log.json").read_text(encoding="utf-8"))
    assert bench["fixture_version"] == "2026.12.1"
    assert bench["source_hash"] == "src-sha256-abc"
    assert bench["target_hash"] is not None
    assert bench["timings_ms"]["source"] == 4.2
    assert "NOT Oracle Database Free or Google BigQuery" in bench["emulator_disclaimer"]
