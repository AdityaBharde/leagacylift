"""Base execution adapter contract and read-only / parameterization guards."""

from __future__ import annotations

from abc import ABC, abstractmethod
import re
from typing import Any

from legacylift.models import ExecutionResult


class ReadOnlyViolationError(PermissionError):
    """Raised when a non-read-only or disallowed SQL statement is submitted."""


_FORBIDDEN_KEYWORDS = (
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "CREATE",
    "ALTER",
    "ATTACH",
    "DETACH",
    "COPY",
    "PRAGMA",
    "MERGE",
    "TRUNCATE",
    "GRANT",
    "REVOKE",
    "EXEC",
    "EXECUTE",
    "CALL",
    "BEGIN",
    "DECLARE",
)

_FORBIDDEN_RE = re.compile(
    r"\b(" + "|".join(_FORBIDDEN_KEYWORDS) + r")\b",
    re.IGNORECASE,
)


def strip_comments_and_literals(sql: str) -> str:
    """Remove SQL comments and single-quoted string literals for safe keyword scanning."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        # Line comment --
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
        # Block comment /* ... */
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
        # Single-quoted string literal
        elif ch == "'":
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" '' ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def split_top_level_args(arg_str: str) -> list[str]:
    """Split comma-separated SQL function arguments respecting parentheses and quotes."""
    args: list[str] = []
    current: list[str] = []
    depth = 0
    in_quote = False
    i = 0
    n = len(arg_str)
    while i < n:
        ch = arg_str[i]
        if in_quote:
            current.append(ch)
            if ch == "'":
                if i + 1 < n and arg_str[i + 1] == "'":
                    current.append(arg_str[i + 1])
                    i += 2
                    continue
                in_quote = False
        else:
            if ch == "'":
                in_quote = True
                current.append(ch)
            elif ch == "(":
                depth += 1
                current.append(ch)
            elif ch == ")":
                depth -= 1
                current.append(ch)
            elif ch == "," and depth == 0:
                args.append("".join(current).strip())
                current = []
                i += 1
                continue
            else:
                current.append(ch)
        i += 1
    tail = "".join(current).strip()
    if tail:
        args.append(tail)
    return args


def rewrite_function_calls(
    sql: str,
    func_name: str,
    rewriter: Any,
) -> str:
    """Rewrite all occurrences of `func_name(...)` outside string literals."""
    pattern = re.compile(rf"\b{re.escape(func_name)}\s*\(", re.IGNORECASE)
    result: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        if sql[i] == "'":
            start = i
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            result.append(sql[start:i])
            continue

        match = pattern.match(sql, i)
        if match:
            open_paren_idx = match.end() - 1
            depth = 1
            j = open_paren_idx + 1
            in_quote = False
            while j < n and depth > 0:
                ch = sql[j]
                if in_quote:
                    if ch == "'":
                        if j + 1 < n and sql[j + 1] == "'":
                            j += 2
                            continue
                        in_quote = False
                else:
                    if ch == "'":
                        in_quote = True
                    elif ch == "(":
                        depth += 1
                    elif ch == ")":
                        depth -= 1
                j += 1
            if depth == 0:
                inner = sql[open_paren_idx + 1 : j - 1]
                rewritten_inner = rewrite_function_calls(inner, func_name, rewriter)
                args = split_top_level_args(rewritten_inner)
                result.append(rewriter(args))
                i = j
                continue

        result.append(sql[i])
        i += 1
    return "".join(result)


class BaseExecutionAdapter(ABC):
    """Abstract base class for isolated read-only SQL execution adapters."""

    adapter_name: str = "base"
    is_real_oracle: bool = False
    engine_label: str = "Base Adapter"

    def validate_read_only(self, sql: str) -> str:
        """Ensure SQL is a single read-only SELECT/WITH query without forbidden keywords."""
        stripped = sql.strip()
        if not stripped:
            raise ReadOnlyViolationError("Empty SQL statement is not allowed.")

        cleaned = strip_comments_and_literals(stripped).strip()
        # Allow a single trailing semicolon, reject multi-statement batches
        if cleaned.endswith(";"):
            cleaned = cleaned[:-1].strip()
        if ";" in cleaned:
            raise ReadOnlyViolationError(
                "Multiple SQL statements are not allowed in read-only mode."
            )

        match = _FORBIDDEN_RE.search(cleaned)
        if match:
            raise ReadOnlyViolationError(
                f"Read-only violation: forbidden keyword '{match.group(1).upper()}' detected."
            )

        upper_start = cleaned.lstrip("(").strip().upper()
        if not (upper_start.startswith("SELECT") or upper_start.startswith("WITH")):
            raise ReadOnlyViolationError(
                "Read-only violation: only SELECT or WITH queries are permitted."
            )

        # Return SQL without trailing semicolon for clean embedding/execution
        if stripped.endswith(";"):
            return stripped[:-1].strip()
        return stripped

    def bind_named_parameters(
        self,
        sql: str,
        parameters: dict[str, Any] | None = None,
        allow_at_prefix: bool = False,
    ) -> tuple[str, list[Any]]:
        """Replace :param (and optionally @param) outside literals with ? placeholders."""
        params = parameters or {}
        bound_values: list[Any] = []
        out: list[str] = []
        i = 0
        n = len(sql)
        prefixes = (":", "@") if allow_at_prefix else (":",)

        while i < n:
            ch = sql[i]
            if ch == "'":
                start = i
                i += 1
                while i < n:
                    if sql[i] == "'":
                        if i + 1 < n and sql[i + 1] == "'":
                            i += 2
                            continue
                        i += 1
                        break
                    i += 1
                out.append(sql[start:i])
                continue

            # Skip ::type casts in DuckDB/Postgres syntax
            if ch == ":" and i + 1 < n and sql[i + 1] == ":":
                out.append("::")
                i += 2
                continue

            if ch in prefixes and i + 1 < n and (sql[i + 1].isalpha() or sql[i + 1] == "_"):
                j = i + 1
                while j < n and (sql[j].isalnum() or sql[j] == "_"):
                    j += 1
                name = sql[i + 1 : j]
                if name not in params:
                    raise ValueError(f"Missing required query parameter: '{name}'")
                out.append("?")
                bound_values.append(params[name])
                i = j
                continue

            out.append(ch)
            i += 1

        return "".join(out), bound_values

    @abstractmethod
    def execute(
        self,
        sql: str,
        dataset: dict[str, list[dict[str, Any]]],
        parameters: dict[str, Any] | None = None,
        timeout_seconds: float = 30.0,
        max_rows: int = 10000,
        memory_limit_mb: int = 512,
    ) -> ExecutionResult:
        """Execute a read-only SQL query against an isolated dataset."""
