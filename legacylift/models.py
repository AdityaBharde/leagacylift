"""Shared data models and module contracts for LegacyLift AI."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal
from pydantic import BaseModel, Field


class TargetDialect(str, Enum):
    PYSPARK = "pyspark"
    BIGQUERY = "bigquery"


class MigrationState(str, Enum):
    IMPORTED = "IMPORTED"
    PARSED = "PARSED"
    FLAGGED_UNSUPPORTED = "FLAGGED_UNSUPPORTED"
    CONVERTED = "CONVERTED"
    AI_PROPOSED = "AI_PROPOSED"
    PARITY_FAILED = "PARITY_FAILED"
    PARITY_PASSED = "PARITY_PASSED"
    PENDING_REVIEW = "PENDING_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class UnsupportedConstruct(BaseModel):
    code: str
    description: str
    line: int | None = None
    snippet: str | None = None
    severity: Literal["error", "warning"] = "error"


class ParseResult(BaseModel):
    source_hash: str
    dialect: str = "oracle"
    statement_count: int
    statement_types: list[str] = Field(default_factory=list)
    tables: list[str] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    functions: list[str] = Field(default_factory=list)
    joins: list[str] = Field(default_factory=list)
    ctes: list[str] = Field(default_factory=list)
    unsupported_constructs: list[UnsupportedConstruct] = Field(default_factory=list)
    is_supported: bool = True
    normalized_sql: str = ""
    warnings: list[str] = Field(default_factory=list)


class ConversionMappingNote(BaseModel):
    source_construct: str
    target_construct: str
    category: Literal["date", "null", "numeric", "analytic", "syntax", "other"]
    notes: str = ""


class ConversionResult(BaseModel):
    target_dialect: TargetDialect
    source_hash: str
    target_sql: str
    pyspark_wrapper: str | None = None
    deterministic: bool = True
    is_verified: bool = False
    unsupported_constructs: list[UnsupportedConstruct] = Field(default_factory=list)
    mapping_notes: list[ConversionMappingNote] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ColumnSchema(BaseModel):
    name: str
    data_type: str
    nullable: bool = True


class ExecutionResult(BaseModel):
    adapter_name: str
    is_real_oracle: bool = False
    engine_label: str
    columns: list[ColumnSchema] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    elapsed_ms: float = 0.0
    parameters: dict[str, Any] = Field(default_factory=dict)
    read_only_enforced: bool = True
    timeout_seconds: float = 30.0
    memory_limit_mb: int | None = None
    error: str | None = None


class RoundingRule(BaseModel):
    column: str
    scale: int = 2
    mode: Literal["HALF_UP", "HALF_EVEN"] = "HALF_UP"


class ParityCheckDetail(BaseModel):
    check_name: str
    passed: bool
    details: str
    source_value: Any = None
    target_value: Any = None


class ParityReport(BaseModel):
    passed: bool
    schema_match: bool
    row_count_match: bool
    multiset_match: bool
    null_count_match: bool
    aggregate_match: bool
    source_row_count: int
    target_row_count: int
    missing_in_target: list[dict[str, Any]] = Field(default_factory=list)
    extra_in_target: list[dict[str, Any]] = Field(default_factory=list)
    null_count_diffs: dict[str, dict[str, int]] = Field(default_factory=dict)
    aggregate_diffs: dict[str, dict[str, str]] = Field(default_factory=dict)
    rounding_rules_applied: list[RoundingRule] = Field(default_factory=list)
    checks: list[ParityCheckDetail] = Field(default_factory=list)
    summary: str = ""


class AIProposalRecord(BaseModel):
    proposal_id: str
    migration_id: str
    model_name: str
    model_version: str
    prompt: str
    raw_output: str
    proposed_sql: str
    assumptions: list[str] = Field(default_factory=list)
    unverified: bool = True
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class AuditEvent(BaseModel):
    event_id: str
    migration_id: str
    actor: str
    action: str
    from_state: MigrationState | None = None
    to_state: MigrationState | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class MigrationRecord(BaseModel):
    migration_id: str
    name: str
    source_sql: str
    source_hash: str
    source_version: int = 1
    target_dialect: TargetDialect
    target_sql: str | None = None
    target_version: int = 0
    state: MigrationState = MigrationState.IMPORTED
    parse_result: ParseResult | None = None
    conversion_result: ConversionResult | None = None
    parity_report: ParityReport | None = None
    ai_proposals: list[AIProposalRecord] = Field(default_factory=list)
    human_reviewed: bool = False
    reviewer: str | None = None
    review_notes: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
