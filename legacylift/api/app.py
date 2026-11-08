"""FastAPI application and governance state machine for LegacyLift AI."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import Body, FastAPI, HTTPException
from pydantic import BaseModel, Field

from legacylift.ai import AIProposer
from legacylift.api.store import MigrationStore
from legacylift.exports import export_migration_bundle
from legacylift.models import (
    AuditEvent,
    ConversionResult,
    ExecutionResult,
    MigrationRecord,
    MigrationState,
    ParityReport,
    ParseResult,
    RoundingRule,
    TargetDialect,
)


class CreateMigrationRequest(BaseModel):
    name: str
    source_sql: str
    target_dialect: TargetDialect


class ValidateMigrationRequest(BaseModel):
    dataset: dict[str, list[dict[str, Any]]] | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    rounding_rules: list[RoundingRule] = Field(default_factory=list)


class AIProposeRequest(BaseModel):
    guidance: str | None = None


class ReviewMigrationRequest(BaseModel):
    approved: bool
    reviewer: str = ""
    notes: str = ""


def _compute_source_hash(sql: str) -> str:
    from legacylift.parser.oracle_parser import compute_source_hash

    return compute_source_hash(sql)


def _parse_oracle_sql(sql: str) -> ParseResult:
    from legacylift.parser.oracle_parser import parse_oracle_sql

    return parse_oracle_sql(sql)


def _convert_oracle_sql(
    sql: str, target_dialect: TargetDialect, parse_result: ParseResult | None = None
) -> ConversionResult:
    from legacylift.converter.deterministic import convert_oracle_sql

    return convert_oracle_sql(sql, target_dialect, parse_result=parse_result)


def _get_default_dataset() -> tuple[dict[str, list[dict[str, Any]]], str]:
    from legacylift.fixtures.financial_fixtures import (
        FIXTURE_VERSION,
        create_synthetic_dataset,
    )

    return create_synthetic_dataset(), str(FIXTURE_VERSION)


def _execute_on_adapter(
    adapter: Any,
    sql: str,
    dataset: dict[str, list[dict[str, Any]]],
    parameters: dict[str, Any],
) -> ExecutionResult:
    sig = inspect.signature(adapter.execute)
    kwargs: dict[str, Any] = {}
    if "dataset" in sig.parameters:
        kwargs["dataset"] = dataset
    elif hasattr(adapter, "load_dataset"):
        adapter.load_dataset(dataset)
    if "parameters" in sig.parameters:
        kwargs["parameters"] = parameters
    return adapter.execute(sql, **kwargs)


def _run_parity_validation(
    source_sql: str,
    target_sql: str,
    target_dialect: TargetDialect,
    dataset: dict[str, list[dict[str, Any]]],
    parameters: dict[str, Any],
    rounding_rules: list[RoundingRule],
) -> tuple[ExecutionResult, ExecutionResult, ParityReport]:
    from legacylift.adapters import OracleEmulatorAdapter, get_target_adapter
    from legacylift.parity.validator import validate_parity

    source_adapter = OracleEmulatorAdapter()
    target_adapter = get_target_adapter(target_dialect)

    source_exec = _execute_on_adapter(source_adapter, source_sql, dataset, parameters)
    target_exec = _execute_on_adapter(target_adapter, target_sql, dataset, parameters)

    sig = inspect.signature(validate_parity)
    if "rounding_rules" in sig.parameters:
        report = validate_parity(
            source_exec, target_exec, rounding_rules=rounding_rules or None
        )
    else:
        report = validate_parity(source_exec, target_exec)
    return source_exec, target_exec, report


def _has_error_constructs(constructs: list[Any] | None) -> bool:
    if not constructs:
        return False
    return any(getattr(c, "severity", "error") == "error" for c in constructs)


def _log_event(
    store: MigrationStore,
    migration_id: str,
    actor: str,
    action: str,
    from_state: MigrationState | None,
    to_state: MigrationState | None,
    details: dict[str, Any] | None = None,
) -> AuditEvent:
    event = AuditEvent(
        event_id=f"evt-{uuid4().hex[:12]}",
        migration_id=migration_id,
        actor=actor,
        action=action,
        from_state=from_state,
        to_state=to_state,
        details=details or {},
    )
    return store.append_audit_event(event)


def create_app(
    db_url: str | None = None,
    export_root: str | Path = "exports",
) -> FastAPI:
    """Create and configure the LegacyLift AI FastAPI application."""
    application = FastAPI(
        title="LegacyLift AI",
        version="0.1.0",
        description="Governed Oracle SQL to PySpark / BigQuery migration API",
    )
    store = MigrationStore(db_url=db_url)
    export_base = Path(export_root)
    application.state.store = store
    application.state.export_root = export_base

    def _get_or_404(migration_id: str) -> MigrationRecord:
        record = store.get_migration(migration_id)
        if record is None:
            raise HTTPException(
                status_code=404, detail=f"Migration '{migration_id}' not found."
            )
        return record

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "db_backend": store.backend_name}

    @application.post("/migrations", response_model=MigrationRecord, status_code=201)
    def create_migration(payload: CreateMigrationRequest) -> MigrationRecord:
        migration_id = f"mig-{uuid4().hex[:12]}"
        source_hash = _compute_source_hash(payload.source_sql)

        record = MigrationRecord(
            migration_id=migration_id,
            name=payload.name,
            source_sql=payload.source_sql,
            source_hash=source_hash,
            target_dialect=payload.target_dialect,
            state=MigrationState.IMPORTED,
        )
        store.save_migration(record)
        _log_event(
            store,
            migration_id=migration_id,
            actor="system",
            action="IMPORTED",
            from_state=None,
            to_state=MigrationState.IMPORTED,
            details={"name": payload.name, "source_hash": source_hash},
        )

        parse_result = _parse_oracle_sql(payload.source_sql)
        record.parse_result = parse_result
        next_state = (
            MigrationState.PARSED
            if parse_result.is_supported
            and not _has_error_constructs(parse_result.unsupported_constructs)
            else MigrationState.FLAGGED_UNSUPPORTED
        )
        record.state = next_state
        store.save_migration(record)
        _log_event(
            store,
            migration_id=migration_id,
            actor="parser",
            action=next_state.value,
            from_state=MigrationState.IMPORTED,
            to_state=next_state,
            details={
                "is_supported": parse_result.is_supported,
                "unsupported_count": len(parse_result.unsupported_constructs),
            },
        )
        return record

    @application.get("/migrations", response_model=list[MigrationRecord])
    def list_migrations() -> list[MigrationRecord]:
        return store.list_migrations()

    @application.get("/migrations/{migration_id}", response_model=MigrationRecord)
    def get_migration(migration_id: str) -> MigrationRecord:
        return _get_or_404(migration_id)

    @application.get("/migrations/{migration_id}/audit", response_model=list[AuditEvent])
    def get_migration_audit(migration_id: str) -> list[AuditEvent]:
        _get_or_404(migration_id)
        return store.get_audit_events(migration_id)

    @application.post("/migrations/{migration_id}/convert", response_model=MigrationRecord)
    def convert_migration(migration_id: str) -> MigrationRecord:
        record = _get_or_404(migration_id)
        prev_state = record.state
        conversion = _convert_oracle_sql(
            record.source_sql,
            record.target_dialect,
            parse_result=record.parse_result,
        )
        record.conversion_result = conversion
        record.target_sql = conversion.target_sql
        record.target_version += 1
        record.parity_report = None
        record.human_reviewed = False

        next_state = (
            MigrationState.FLAGGED_UNSUPPORTED
            if _has_error_constructs(conversion.unsupported_constructs)
            else MigrationState.CONVERTED
        )
        record.state = next_state
        store.save_migration(record)
        _log_event(
            store,
            migration_id=migration_id,
            actor="converter",
            action="CONVERTED",
            from_state=prev_state,
            to_state=next_state,
            details={
                "target_version": record.target_version,
                "deterministic": conversion.deterministic,
                "unsupported_count": len(conversion.unsupported_constructs),
            },
        )
        return record

    @application.post("/migrations/{migration_id}/validate", response_model=MigrationRecord)
    def validate_migration(
        migration_id: str,
        payload: ValidateMigrationRequest | None = Body(default=None),
    ) -> MigrationRecord:
        record = _get_or_404(migration_id)
        if not record.target_sql or not record.target_sql.strip():
            raise HTTPException(
                status_code=400,
                detail="Cannot validate parity: no target_sql is available. Run /convert or /ai-propose first.",
            )

        req = payload or ValidateMigrationRequest()
        if req.dataset is not None:
            dataset = req.dataset
            fixture_version = "custom"
        else:
            dataset, fixture_version = _get_default_dataset()

        prev_state = record.state
        source_exec, target_exec, report = _run_parity_validation(
            source_sql=record.source_sql,
            target_sql=record.target_sql,
            target_dialect=record.target_dialect,
            dataset=dataset,
            parameters=req.parameters,
            rounding_rules=req.rounding_rules,
        )
        record.parity_report = report
        next_state = (
            MigrationState.PARITY_PASSED if report.passed else MigrationState.PARITY_FAILED
        )
        record.state = next_state
        store.save_migration(record)
        _log_event(
            store,
            migration_id=migration_id,
            actor="validator",
            action="PARITY_VALIDATED",
            from_state=prev_state,
            to_state=next_state,
            details={
                "passed": report.passed,
                "fixture_version": fixture_version,
                "source_row_count": report.source_row_count,
                "target_row_count": report.target_row_count,
                "source_elapsed_ms": source_exec.elapsed_ms,
                "target_elapsed_ms": target_exec.elapsed_ms,
                "source_engine_label": source_exec.engine_label,
                "target_engine_label": target_exec.engine_label,
                "summary": report.summary,
            },
        )
        return record

    @application.post(
        "/migrations/{migration_id}/ai-propose", response_model=MigrationRecord
    )
    def ai_propose_migration(
        migration_id: str,
        payload: AIProposeRequest | None = Body(default=None),
    ) -> MigrationRecord:
        record = _get_or_404(migration_id)
        prev_state = record.state
        req = payload or AIProposeRequest()

        proposer = AIProposer()
        proposal = proposer.propose(
            migration_id=migration_id,
            source_sql=record.source_sql,
            target_dialect=record.target_dialect,
            parse_result=record.parse_result,
            conversion_result=record.conversion_result,
            parity_report=record.parity_report,
            guidance=req.guidance,
        )
        # Enforce unverified=True on creation.
        proposal.unverified = True
        record.ai_proposals.append(proposal)
        record.target_sql = proposal.proposed_sql
        record.target_version += 1
        record.parity_report = None
        record.human_reviewed = False
        record.state = MigrationState.AI_PROPOSED
        store.save_migration(record)
        _log_event(
            store,
            migration_id=migration_id,
            actor="ai_proposer",
            action="AI_PROPOSED",
            from_state=prev_state,
            to_state=MigrationState.AI_PROPOSED,
            details={
                "proposal_id": proposal.proposal_id,
                "model_name": proposal.model_name,
                "model_version": proposal.model_version,
                "unverified": proposal.unverified,
                "target_version": record.target_version,
            },
        )
        return record

    @application.post("/migrations/{migration_id}/review", response_model=MigrationRecord)
    def review_migration(
        migration_id: str, payload: ReviewMigrationRequest
    ) -> MigrationRecord:
        record = _get_or_404(migration_id)
        prev_state = record.state
        reviewer = (payload.reviewer or "").strip()

        if payload.approved:
            # Hard-blocking governance gates:
            if not reviewer:
                raise HTTPException(
                    status_code=400,
                    detail="Approval blocked: reviewer name is required.",
                )
            if record.state == MigrationState.FLAGGED_UNSUPPORTED:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Approval blocked: migration is in FLAGGED_UNSUPPORTED state. "
                        "Resolve unsupported constructs and pass parity validation first."
                    ),
                )
            # Check if unsupported constructs with severity=="error" remain without
            # a parity-validated replacement candidate.
            parse_has_errors = record.parse_result is not None and _has_error_constructs(
                record.parse_result.unsupported_constructs
            )
            conv_has_errors = (
                record.conversion_result is not None
                and _has_error_constructs(record.conversion_result.unsupported_constructs)
            )
            if (parse_has_errors or conv_has_errors) and not record.ai_proposals:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Approval blocked: unsupported constructs with severity 'error' "
                        "remain and no validated replacement candidate has been proposed."
                    ),
                )
            if record.parity_report is None:
                raise HTTPException(
                    status_code=400,
                    detail="Approval blocked: parity validation has not been run.",
                )
            if not record.parity_report.passed:
                raise HTTPException(
                    status_code=400,
                    detail="Approval blocked: parity validation failed.",
                )

            record.human_reviewed = True
            record.reviewer = reviewer
            record.review_notes = payload.notes
            record.state = MigrationState.APPROVED
            if record.conversion_result is not None:
                record.conversion_result.is_verified = True
            if record.ai_proposals:
                record.ai_proposals[-1].unverified = False
            store.save_migration(record)
            _log_event(
                store,
                migration_id=migration_id,
                actor=reviewer,
                action="APPROVED",
                from_state=prev_state,
                to_state=MigrationState.APPROVED,
                details={"notes": payload.notes},
            )
            return record

        # Rejected path
        record.human_reviewed = bool(reviewer)
        record.reviewer = reviewer or None
        record.review_notes = payload.notes
        record.state = MigrationState.REJECTED
        store.save_migration(record)
        _log_event(
            store,
            migration_id=migration_id,
            actor=reviewer or "reviewer",
            action="REJECTED",
            from_state=prev_state,
            to_state=MigrationState.REJECTED,
            details={"notes": payload.notes},
        )
        return record

    @application.post("/migrations/{migration_id}/export")
    def export_migration(migration_id: str) -> dict[str, Any]:
        record = _get_or_404(migration_id)
        out_dir = export_base / migration_id
        benchmark_info: dict[str, Any] = {}
        events = store.get_audit_events(migration_id)
        parity_events = [e for e in events if e.action == "PARITY_VALIDATED"]
        if parity_events:
            latest = parity_events[-1].details
            benchmark_info = {
                "fixture_version": latest.get("fixture_version"),
                "timings_ms": {
                    "source_elapsed_ms": latest.get("source_elapsed_ms"),
                    "target_elapsed_ms": latest.get("target_elapsed_ms"),
                },
                "adapter_labels": {
                    "source": latest.get(
                        "source_engine_label",
                        "DuckDB Oracle-Subset Local Emulator (NOT Oracle Database Free)",
                    ),
                    "target": latest.get(
                        "target_engine_label",
                        f"{record.target_dialect.value}_local_emulator",
                    ),
                },
            }
        files = export_migration_bundle(
            record=record, output_dir=out_dir, benchmark_info=benchmark_info
        )
        _log_event(
            store,
            migration_id=migration_id,
            actor="exporter",
            action="EXPORTED",
            from_state=record.state,
            to_state=record.state,
            details={"output_dir": str(out_dir), "files": files},
        )
        return {
            "migration_id": migration_id,
            "output_dir": str(out_dir),
            "files": files,
        }

    return application


app = create_app()
