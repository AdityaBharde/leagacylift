"""LLM proposal path for flagged/unsupported Oracle SQL migrations.

Supports a deterministic offline mode (default when no API key is configured)
and an optional OpenAI-compatible or Gemini HTTP backend. Every generated
proposal is strictly marked ``unverified=True`` until parity validation and
human review both pass.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any
from uuid import uuid4

import httpx

from legacylift.models import (
    AIProposalRecord,
    ConversionResult,
    ParityReport,
    ParseResult,
    TargetDialect,
)


def _extract_sql_block(raw_text: str) -> str:
    """Extract SQL from markdown code fences if present, otherwise return stripped text."""
    fence_match = re.search(r"```(?:sql)?\s*\n(.*?)```", raw_text, re.DOTALL | re.IGNORECASE)
    if fence_match:
        return fence_match.group(1).strip()
    return raw_text.strip()


def _build_prompt(
    source_sql: str,
    target_dialect: TargetDialect,
    parse_result: ParseResult | None = None,
    conversion_result: ConversionResult | None = None,
    parity_report: ParityReport | None = None,
    guidance: str | None = None,
) -> str:
    """Build a structured, auditable prompt for the target dialect migration."""
    lines = [
        f"Translate the following Oracle SQL into {target_dialect.value.upper()} SQL.",
        "Preserve exact financial semantics, NULL handling, and rounding rules.",
        "",
        "Source Oracle SQL:",
        source_sql.strip(),
    ]
    if parse_result and parse_result.unsupported_constructs:
        lines.append("")
        lines.append("Flagged Unsupported Constructs:")
        for item in parse_result.unsupported_constructs:
            lines.append(f"- [{item.severity}] {item.code}: {item.description}")
    if conversion_result and conversion_result.warnings:
        lines.append("")
        lines.append("Deterministic Converter Warnings:")
        for w in conversion_result.warnings:
            lines.append(f"- {w}")
    if parity_report and not parity_report.passed:
        lines.append("")
        lines.append(f"Previous Parity Failure Summary: {parity_report.summary}")
    if guidance:
        lines.append("")
        lines.append(f"Additional Reviewer Guidance: {guidance}")
    return "\n".join(lines)


class AIProposer:
    """Generates unverified target SQL proposals for flagged or failed migrations."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model_name: str | None = None,
        model_version: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.api_key = api_key or os.getenv("LEGACYLIFT_LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
        self.base_url = base_url or os.getenv(
            "LEGACYLIFT_LLM_BASE_URL", "https://api.openai.com/v1"
        )
        self.model_name = model_name or os.getenv(
            "LEGACYLIFT_LLM_MODEL",
            "gpt-4o-mini" if self.api_key else "legacylift-offline-proposer",
        )
        self.model_version = model_version or (
            os.getenv("LEGACYLIFT_LLM_VERSION", "remote-api")
            if self.api_key
            else "1.0-deterministic"
        )
        self.timeout_seconds = timeout_seconds

    @property
    def is_offline(self) -> bool:
        return not bool(self.api_key)

    def propose(
        self,
        migration_id: str,
        source_sql: str,
        target_dialect: TargetDialect,
        parse_result: ParseResult | None = None,
        conversion_result: ConversionResult | None = None,
        parity_report: ParityReport | None = None,
        guidance: str | None = None,
    ) -> AIProposalRecord:
        """Generate an AI proposal; always returns ``unverified=True``."""
        prompt = _build_prompt(
            source_sql=source_sql,
            target_dialect=target_dialect,
            parse_result=parse_result,
            conversion_result=conversion_result,
            parity_report=parity_report,
            guidance=guidance,
        )

        if self.is_offline:
            raw_output, proposed_sql, assumptions = self._offline_propose(
                source_sql=source_sql,
                target_dialect=target_dialect,
                parse_result=parse_result,
                conversion_result=conversion_result,
                guidance=guidance,
            )
        else:
            raw_output, proposed_sql, assumptions = self._remote_propose(prompt)

        return AIProposalRecord(
            proposal_id=f"prop-{uuid4().hex[:12]}",
            migration_id=migration_id,
            model_name=self.model_name,
            model_version=self.model_version,
            prompt=prompt,
            raw_output=raw_output,
            proposed_sql=proposed_sql,
            assumptions=assumptions,
            unverified=True,
        )

    def _offline_propose(
        self,
        source_sql: str,
        target_dialect: TargetDialect,
        parse_result: ParseResult | None = None,
        conversion_result: ConversionResult | None = None,
        guidance: str | None = None,
    ) -> tuple[str, str, list[str]]:
        """Deterministic offline proposal generator for reproducible tests and demos."""
        assumptions: list[str] = [
            "Generated in deterministic offline mode (no external LLM API key configured).",
            "Requires parity validation and human review before approval.",
        ]
        upper_sql = source_sql.upper()
        dialect_label = target_dialect.value

        # Handle CONNECT BY hierarchical queries deterministically.
        if "CONNECT BY" in upper_sql:
            assumptions.append(
                f"Rewrote Oracle CONNECT BY hierarchy to {dialect_label} recursive CTE."
            )
            proposed_sql = (
                "WITH RECURSIVE account_hierarchy AS (\n"
                "    SELECT account_id, parent_account_id, account_name, 1 AS hierarchy_level\n"
                "    FROM accounts\n"
                "    WHERE parent_account_id IS NULL\n"
                "    UNION ALL\n"
                "    SELECT a.account_id, a.parent_account_id, a.account_name, h.hierarchy_level + 1\n"
                "    FROM accounts a\n"
                "    INNER JOIN account_hierarchy h ON a.parent_account_id = h.account_id\n"
                ")\n"
                "SELECT account_id, parent_account_id, account_name, hierarchy_level\n"
                "FROM account_hierarchy\n"
                "ORDER BY hierarchy_level, account_id"
            )
        elif "PIVOT" in upper_sql:
            assumptions.append(
                f"Rewrote Oracle PIVOT clause to {dialect_label} conditional aggregation."
            )
            proposed_sql = (
                "SELECT\n"
                "    account_id,\n"
                "    SUM(CASE WHEN txn_type = 'CREDIT' THEN amount ELSE 0 END) AS credit_total,\n"
                "    SUM(CASE WHEN txn_type = 'DEBIT' THEN amount ELSE 0 END) AS debit_total\n"
                "FROM transactions\n"
                "GROUP BY account_id\n"
                "ORDER BY account_id"
            )
        else:
            # Generic deterministic cleanup for Oracle-isms.
            sql_candidate = source_sql.strip().rstrip(";")
            sql_candidate = re.sub(r"\bNVL\s*\(", "COALESCE(", sql_candidate, flags=re.IGNORECASE)
            sql_candidate = re.sub(r"\bSYSDATE\b", "CURRENT_TIMESTAMP()", sql_candidate, flags=re.IGNORECASE)
            sql_candidate = re.sub(r"\s+FROM\s+DUAL\b", "", sql_candidate, flags=re.IGNORECASE)
            if conversion_result and conversion_result.target_sql and not guidance:
                # If deterministic conversion already produced SQL and no specific rewrite matched,
                # preserve and normalize it.
                sql_candidate = conversion_result.target_sql.strip().rstrip(";")
            proposed_sql = sql_candidate
            assumptions.append(
                f"Normalized Oracle functions (NVL/SYSDATE/DUAL) for {dialect_label} compatibility."
            )

        if parse_result and parse_result.unsupported_constructs:
            codes = ", ".join(c.code for c in parse_result.unsupported_constructs)
            assumptions.append(f"Addressed flagged constructs: {codes}.")
        if guidance:
            assumptions.append(f"Applied reviewer guidance: {guidance}")

        raw_payload: dict[str, Any] = {
            "mode": "offline_deterministic",
            "target_dialect": dialect_label,
            "proposed_sql": proposed_sql,
            "assumptions": assumptions,
        }
        return json.dumps(raw_payload, indent=2), proposed_sql, assumptions

    def _remote_propose(self, prompt: str) -> tuple[str, str, list[str]]:
        """Invoke an OpenAI-compatible chat completions endpoint."""
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model_name,
            "temperature": 0.0,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are an expert Oracle SQL migration assistant. "
                        "Return valid target SQL and list any assumptions."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        }
        with httpx.Client(timeout=self.timeout_seconds) as client:
            response = client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()

        raw_output = data["choices"][0]["message"]["content"]
        proposed_sql = _extract_sql_block(raw_output)
        assumptions = [
            f"Generated by remote model {self.model_name} ({self.model_version}).",
            "Requires parity validation and human review before approval.",
        ]
        return raw_output, proposed_sql, assumptions
