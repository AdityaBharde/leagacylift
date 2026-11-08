"""Reproducible bundle exporter for LegacyLift AI migrations."""

from __future__ import annotations

import hashlib
import json
import platform
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from legacylift.models import MigrationRecord


EMULATOR_DISCLAIMER = (
    "NOTE: Local execution emulators (SQLite/DuckDB/local PySpark) are NOT "
    "Oracle Database Free or Google BigQuery. Passing parity on local emulators "
    "is a pre-flight gate only; final production cutover requires validation "
    "against target production database engines."
)


def _sha256_text(text: str | None) -> str | None:
    if text is None:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _resolve_fixture_version(benchmark_info: dict[str, Any]) -> str:
    if "fixture_version" in benchmark_info and benchmark_info["fixture_version"]:
        return str(benchmark_info["fixture_version"])
    try:
        from legacylift.fixtures.financial_fixtures import FIXTURE_VERSION

        return str(FIXTURE_VERSION)
    except Exception:
        return "unknown"


def _build_change_summary(record: MigrationRecord) -> str:
    lines: list[str] = [
        f"# Migration Change Summary: {record.name} (`{record.migration_id}`)",
        "",
        f"- **State**: `{record.state.value}`",
        f"- **Target Dialect**: `{record.target_dialect.value}`",
        f"- **Source Version / Hash**: `v{record.source_version}` / `{record.source_hash}`",
        f"- **Target Version**: `v{record.target_version}`",
        f"- **Human Reviewed**: `{record.human_reviewed}`"
        + (f" (Reviewer: `{record.reviewer}`)" if record.reviewer else ""),
        "",
    ]

    if record.review_notes:
        lines.extend(["## Review Notes", "", record.review_notes, ""])

    if record.parse_result:
        lines.extend(
            [
                "## Parse & Compatibility Analysis",
                "",
                f"- **Supported**: `{record.parse_result.is_supported}`",
                f"- **Statement Count**: `{record.parse_result.statement_count}`",
                f"- **Tables**: {', '.join(record.parse_result.tables) or 'None'}",
                f"- **Functions**: {', '.join(record.parse_result.functions) or 'None'}",
            ]
        )
        if record.parse_result.unsupported_constructs:
            lines.append("- **Unsupported Constructs**:")
            for item in record.parse_result.unsupported_constructs:
                lines.append(f"  - `[{item.severity}] {item.code}`: {item.description}")
        lines.append("")

    if record.conversion_result and record.conversion_result.mapping_notes:
        lines.extend(["## Deterministic Mapping Notes", ""])
        for note in record.conversion_result.mapping_notes:
            lines.append(
                f"- **{note.category}**: `{note.source_construct}` -> "
                f"`{note.target_construct}`"
                + (f" ({note.notes})" if note.notes else "")
            )
        lines.append("")

    if record.ai_proposals:
        lines.extend(["## AI Proposals", ""])
        for prop in record.ai_proposals:
            lines.append(
                f"- `{prop.proposal_id}` | model=`{prop.model_name}` (`{prop.model_version}`) "
                f"| unverified=`{prop.unverified}`"
            )
            for assumption in prop.assumptions:
                lines.append(f"  - Assumption: {assumption}")
        lines.append("")

    if record.parity_report:
        lines.extend(
            [
                "## Parity Validation",
                "",
                f"- **Passed**: `{record.parity_report.passed}`",
                f"- **Schema Match**: `{record.parity_report.schema_match}`",
                f"- **Row Count Match**: `{record.parity_report.row_count_match}` "
                f"({record.parity_report.source_row_count} vs {record.parity_report.target_row_count})",
                f"- **Multiset Match**: `{record.parity_report.multiset_match}`",
                f"- **Null Count Match**: `{record.parity_report.null_count_match}`",
                f"- **Aggregate Match**: `{record.parity_report.aggregate_match}`",
                f"- **Summary**: {record.parity_report.summary}",
                "",
            ]
        )

    lines.extend(["## Disclaimer", "", EMULATOR_DISCLAIMER, ""])
    return "\n".join(lines)


def export_migration_bundle(
    record: MigrationRecord,
    output_dir: Path,
    benchmark_info: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Export a reproducible migration bundle to ``output_dir``.

    Writes:
    - ``target.sql``
    - ``compatibility_report.json``
    - ``change_summary.md``
    - ``parity_report.json``
    - ``benchmark_log.json``
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    info = dict(benchmark_info or {})

    # 1. target.sql
    target_sql_path = output_dir / "target.sql"
    is_verified = bool(
        record.human_reviewed
        and record.parity_report is not None
        and record.parity_report.passed
    )
    target_header = (
        f"-- Migration ID: {record.migration_id}\n"
        f"-- Target Dialect: {record.target_dialect.value}\n"
        f"-- Target Version: v{record.target_version}\n"
        f"-- Verified: {is_verified}\n\n"
    )
    target_sql_content = target_header + (record.target_sql or "-- No target SQL generated.\n")
    target_sql_path.write_text(target_sql_content, encoding="utf-8")

    # 2. compatibility_report.json
    compat_path = output_dir / "compatibility_report.json"
    compat_payload = {
        "migration_id": record.migration_id,
        "name": record.name,
        "state": record.state.value,
        "source_hash": record.source_hash,
        "source_version": record.source_version,
        "target_dialect": record.target_dialect.value,
        "target_version": record.target_version,
        "human_reviewed": record.human_reviewed,
        "reviewer": record.reviewer,
        "review_notes": record.review_notes,
        "parse_result": record.parse_result.model_dump(mode="json") if record.parse_result else None,
        "conversion_result": (
            record.conversion_result.model_dump(mode="json")
            if record.conversion_result
            else None
        ),
        "ai_proposals": [p.model_dump(mode="json") for p in record.ai_proposals],
    }
    compat_path.write_text(json.dumps(compat_payload, indent=2), encoding="utf-8")

    # 3. change_summary.md
    summary_path = output_dir / "change_summary.md"
    summary_path.write_text(_build_change_summary(record), encoding="utf-8")

    # 4. parity_report.json
    parity_path = output_dir / "parity_report.json"
    if record.parity_report is not None:
        parity_payload = record.parity_report.model_dump(mode="json")
    else:
        parity_payload = {"status": "not_run", "passed": False}
    parity_path.write_text(json.dumps(parity_payload, indent=2), encoding="utf-8")

    # 5. benchmark_log.json
    benchmark_path = output_dir / "benchmark_log.json"
    benchmark_payload = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "migration_id": record.migration_id,
        "fixture_version": _resolve_fixture_version(info),
        "source_hash": record.source_hash,
        "target_hash": _sha256_text(record.target_sql),
        "environment": {
            "python_version": platform.python_version(),
            "os": platform.platform(),
            "adapter_labels": info.get(
                "adapter_labels",
                {
                    "source": "DuckDB Oracle-Subset Local Emulator (NOT Oracle Database Free)",
                    "target": f"{record.target_dialect.value}_local_emulator",
                },
            ),
        },
        "timings_ms": info.get("timings_ms", {}),
        "workload": info.get(
            "workload",
            {
                "source_row_count": (
                    record.parity_report.source_row_count if record.parity_report else None
                ),
                "target_row_count": (
                    record.parity_report.target_row_count if record.parity_report else None
                ),
            },
        ),
        "emulator_disclaimer": EMULATOR_DISCLAIMER,
    }
    benchmark_path.write_text(json.dumps(benchmark_payload, indent=2), encoding="utf-8")

    return {
        "target.sql": str(target_sql_path),
        "compatibility_report.json": str(compat_path),
        "change_summary.md": str(summary_path),
        "parity_report.json": str(parity_path),
        "benchmark_log.json": str(benchmark_path),
    }
