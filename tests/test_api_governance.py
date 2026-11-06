"""Unit tests for FastAPI governance endpoints, persistence store, and approval gates."""

from __future__ import annotations

import hashlib
import importlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

app_module = importlib.import_module("legacylift.api.app")
from legacylift.api.app import create_app
from legacylift.api.store import MigrationStore
from legacylift.models import (
    AuditEvent,
    ConversionResult,
    ExecutionResult,
    MigrationState,
    ParityReport,
    ParseResult,
    TargetDialect,
    UnsupportedConstruct,
)


def _install_mock_pipeline(monkeypatch: pytest.MonkeyPatch, *, parity_passes: bool = True):
    """Patch parser, converter, fixtures, and parity runner for isolated API governance tests."""

    def fake_hash(sql: str) -> str:
        return hashlib.sha256(sql.encode("utf-8")).hexdigest()

    def fake_parse(sql: str) -> ParseResult:
        if "CONNECT BY" in sql.upper():
            return ParseResult(
                source_hash=fake_hash(sql),
                statement_count=1,
                statement_types=["SELECT"],
                tables=["accounts"],
                unsupported_constructs=[
                    UnsupportedConstruct(
                        code="ORACLE_CONNECT_BY",
                        description="CONNECT BY is not supported in deterministic mode.",
                        severity="error",
                    )
                ],
                is_supported=False,
            )
        return ParseResult(
            source_hash=fake_hash(sql),
            statement_count=1,
            statement_types=["SELECT"],
            tables=["accounts"],
            functions=["NVL"],
            is_supported=True,
        )

    def fake_convert(
        sql: str, target_dialect: TargetDialect, parse_result: ParseResult | None = None
    ) -> ConversionResult:
        if parse_result and not parse_result.is_supported:
            return ConversionResult(
                target_dialect=target_dialect,
                source_hash=fake_hash(sql),
                target_sql="-- UNSUPPORTED: manual or AI rewrite required",
                deterministic=True,
                is_verified=False,
                unsupported_constructs=parse_result.unsupported_constructs,
            )
        return ConversionResult(
            target_dialect=target_dialect,
            source_hash=fake_hash(sql),
            target_sql="SELECT account_id, COALESCE(balance, 0) AS balance FROM accounts",
            deterministic=True,
            is_verified=False,
        )

    def fake_dataset():
        return {"accounts": [{"account_id": 1, "balance": 100.0}]}, "test-fixture-v1"

    def fake_parity(
        source_sql: str,
        target_sql: str,
        target_dialect: TargetDialect,
        dataset,
        parameters,
        rounding_rules,
    ):
        src_exec = ExecutionResult(
            adapter_name="oracle_emulator",
            engine_label="sqlite_emulator",
            row_count=1,
            elapsed_ms=1.5,
        )
        tgt_exec = ExecutionResult(
            adapter_name=f"{target_dialect.value}_emulator",
            engine_label="duckdb_emulator",
            row_count=1 if parity_passes else 0,
            elapsed_ms=1.2,
        )
        report = ParityReport(
            passed=parity_passes,
            schema_match=parity_passes,
            row_count_match=parity_passes,
            multiset_match=parity_passes,
            null_count_match=parity_passes,
            aggregate_match=parity_passes,
            source_row_count=1,
            target_row_count=1 if parity_passes else 0,
            summary="Parity passed" if parity_passes else "Row count mismatch",
        )
        return src_exec, tgt_exec, report

    monkeypatch.setattr(app_module, "_compute_source_hash", fake_hash)
    monkeypatch.setattr(app_module, "_parse_oracle_sql", fake_parse)
    monkeypatch.setattr(app_module, "_convert_oracle_sql", fake_convert)
    monkeypatch.setattr(app_module, "_get_default_dataset", fake_dataset)
    monkeypatch.setattr(app_module, "_run_parity_validation", fake_parity)


def test_store_roundtrip_and_chronological_audit():
    store = MigrationStore(db_url=":memory:")
    try:
        from legacylift.models import MigrationRecord

        rec = MigrationRecord(
            migration_id="mig-store-1",
            name="test_mig",
            source_sql="SELECT 1 FROM DUAL",
            source_hash="abc",
            target_dialect=TargetDialect.BIGQUERY,
        )
        store.save_migration(rec)
        loaded = store.get_migration("mig-store-1")
        assert loaded is not None
        assert loaded.name == "test_mig"

        store.append_audit_event(
            AuditEvent(
                event_id="evt-1",
                migration_id="mig-store-1",
                actor="system",
                action="IMPORTED",
                to_state=MigrationState.IMPORTED,
            )
        )
        store.append_audit_event(
            AuditEvent(
                event_id="evt-2",
                migration_id="mig-store-1",
                actor="parser",
                action="PARSED",
                from_state=MigrationState.IMPORTED,
                to_state=MigrationState.PARSED,
            )
        )
        events = store.get_audit_events("mig-store-1")
        assert [e.action for e in events] == ["IMPORTED", "PARSED"]
    finally:
        store.close()


def test_api_lifecycle_and_hard_blocking_gates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _install_mock_pipeline(monkeypatch, parity_passes=True)
    app = create_app(db_url=":memory:", export_root=tmp_path / "exports")
    client = TestClient(app)

    assert client.get("/health").json() == {"status": "ok", "db_backend": "sqlite"}

    # 1. Import supported query
    resp = client.post(
        "/migrations",
        json={
            "name": "daily_balances",
            "source_sql": "SELECT account_id, NVL(balance, 0) FROM accounts",
            "target_dialect": "bigquery",
        },
    )
    assert resp.status_code == 201
    mig = resp.json()
    mig_id = mig["migration_id"]
    assert mig["state"] == "PARSED"

    # Hard-block: cannot approve before convert & parity
    block_no_parity = client.post(
        f"/migrations/{mig_id}/review",
        json={"approved": True, "reviewer": "alice", "notes": "premature"},
    )
    assert block_no_parity.status_code == 400
    assert "parity validation has not been run" in block_no_parity.json()["detail"].lower()

    # 2. Convert
    conv_resp = client.post(f"/migrations/{mig_id}/convert")
    assert conv_resp.status_code == 200
    assert conv_resp.json()["state"] == "CONVERTED"
    assert conv_resp.json()["target_version"] == 1

    # 3. Validate parity (passes)
    val_resp = client.post(f"/migrations/{mig_id}/validate")
    assert val_resp.status_code == 200
    assert val_resp.json()["state"] == "PARITY_PASSED"

    # Hard-block: missing reviewer
    block_no_reviewer = client.post(
        f"/migrations/{mig_id}/review",
        json={"approved": True, "reviewer": "   ", "notes": "no reviewer"},
    )
    assert block_no_reviewer.status_code == 400
    assert "reviewer" in block_no_reviewer.json()["detail"].lower()

    # 4. Approve cleanly
    approve_resp = client.post(
        f"/migrations/{mig_id}/review",
        json={"approved": True, "reviewer": "alice", "notes": "Looks good"},
    )
    assert approve_resp.status_code == 200
    approved = approve_resp.json()
    assert approved["state"] == "APPROVED"
    assert approved["human_reviewed"] is True
    assert approved["conversion_result"]["is_verified"] is True

    # 5. Export bundle
    exp_resp = client.post(f"/migrations/{mig_id}/export")
    assert exp_resp.status_code == 200
    exp_data = exp_resp.json()
    for fname in (
        "target.sql",
        "compatibility_report.json",
        "change_summary.md",
        "parity_report.json",
        "benchmark_log.json",
    ):
        assert Path(exp_data["files"][fname]).exists()

    # 6. Audit trail is chronological
    audit = client.get(f"/migrations/{mig_id}/audit").json()
    actions = [e["action"] for e in audit]
    assert actions == [
        "IMPORTED",
        "PARSED",
        "CONVERTED",
        "PARITY_VALIDATED",
        "APPROVED",
        "EXPORTED",
    ]


def test_failed_parity_blocks_approval_and_allows_rejection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _install_mock_pipeline(monkeypatch, parity_passes=False)
    app = create_app(db_url=":memory:", export_root=tmp_path / "exports")
    client = TestClient(app)

    mig_id = client.post(
        "/migrations",
        json={
            "name": "bad_conversion",
            "source_sql": "SELECT account_id, NVL(balance, 0) FROM accounts",
            "target_dialect": "pyspark",
        },
    ).json()["migration_id"]

    client.post(f"/migrations/{mig_id}/convert")
    val = client.post(f"/migrations/{mig_id}/validate").json()
    assert val["state"] == "PARITY_FAILED"

    # Approval must be blocked
    blocked = client.post(
        f"/migrations/{mig_id}/review",
        json={"approved": True, "reviewer": "bob", "notes": "force approve"},
    )
    assert blocked.status_code == 400
    assert "parity validation failed" in blocked.json()["detail"].lower()

    # Rejection succeeds
    rejected = client.post(
        f"/migrations/{mig_id}/review",
        json={"approved": False, "reviewer": "bob", "notes": "Parity failed"},
    )
    assert rejected.status_code == 200
    assert rejected.json()["state"] == "REJECTED"


def test_flagged_unsupported_and_ai_proposal_verification_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _install_mock_pipeline(monkeypatch, parity_passes=True)
    app = create_app(db_url=":memory:", export_root=tmp_path / "exports")
    client = TestClient(app)

    # Import unsupported CONNECT BY query
    mig = client.post(
        "/migrations",
        json={
            "name": "hierarchy_report",
            "source_sql": "SELECT account_id FROM accounts CONNECT BY PRIOR account_id = parent_account_id",
            "target_dialect": "bigquery",
        },
    ).json()
    mig_id = mig["migration_id"]
    assert mig["state"] == "FLAGGED_UNSUPPORTED"

    # Cannot approve in FLAGGED_UNSUPPORTED state
    blocked = client.post(
        f"/migrations/{mig_id}/review",
        json={"approved": True, "reviewer": "alice", "notes": "skip"},
    )
    assert blocked.status_code == 400
    assert "flagged_unsupported" in blocked.json()["detail"].lower()

    # Invoke AI proposer -> unverified=True
    ai_resp = client.post(f"/migrations/{mig_id}/ai-propose", json={"guidance": "Use CTE"})
    assert ai_resp.status_code == 200
    ai_mig = ai_resp.json()
    assert ai_mig["state"] == "AI_PROPOSED"
    assert ai_mig["ai_proposals"][-1]["unverified"] is True

    # Cannot approve AI proposal before parity validation
    blocked_ai = client.post(
        f"/migrations/{mig_id}/review",
        json={"approved": True, "reviewer": "alice", "notes": "trust ai"},
    )
    assert blocked_ai.status_code == 400

    # Validate parity -> passes, but proposal still unverified until human review
    val_mig = client.post(f"/migrations/{mig_id}/validate").json()
    assert val_mig["state"] == "PARITY_PASSED"
    assert val_mig["ai_proposals"][-1]["unverified"] is True

    # Human review approves -> now unverified becomes False
    approved = client.post(
        f"/migrations/{mig_id}/review",
        json={"approved": True, "reviewer": "alice", "notes": "Verified CTE"},
    ).json()
    assert approved["state"] == "APPROVED"
    assert approved["ai_proposals"][-1]["unverified"] is False
