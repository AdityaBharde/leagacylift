"""Conservative Oracle SQL parser using SQLGlot."""

from __future__ import annotations

import hashlib
import re
from typing import Iterable

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from legacylift.models import ParseResult, UnsupportedConstruct

_SUPPORTED_ROOT_TYPES = (
    exp.Select,
    exp.Union,
    exp.Intersect,
    exp.Except,
    exp.Subquery,
)

_DML_DDL_MAP: tuple[tuple[type[exp.Expression], str], ...] = (
    (exp.Insert, "INSERT"),
    (exp.Update, "UPDATE"),
    (exp.Delete, "DELETE"),
    (exp.Merge, "MERGE"),
    (exp.Create, "CREATE"),
    (exp.Drop, "DROP"),
    (exp.Alter, "ALTER"),
)

_PLSQL_PATTERNS: tuple[tuple[str, str, str], ...] = (
    (
        "PLSQL_BLOCK",
        r"\b(?:DECLARE|BEGIN)\b",
        "PL/SQL anonymous block (DECLARE/BEGIN) is not supported for deterministic conversion.",
    ),
    (
        "PLSQL_PROGRAM",
        r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:PROCEDURE|FUNCTION|TRIGGER|PACKAGE)\b",
        "PL/SQL stored program unit (PROCEDURE/FUNCTION/TRIGGER/PACKAGE) is not supported.",
    ),
    (
        "PLSQL_CURSOR",
        r"\bCURSOR\b",
        "PL/SQL CURSOR construct is not supported.",
    ),
    (
        "PLSQL_LOOP",
        r"\b(?:FOR\s+\w+\s+IN\b.*\bLOOP|WHILE\b.*\bLOOP|END\s+LOOP|\bLOOP)\b",
        "PL/SQL LOOP construct is not supported.",
    ),
    (
        "PLSQL_EXECUTE_IMMEDIATE",
        r"\bEXECUTE\s+IMMEDIATE\b",
        "Dynamic SQL (EXECUTE IMMEDIATE) is not supported.",
    ),
    (
        "PLSQL_RAISE_ERROR",
        r"\bRAISE_APPLICATION_ERROR\b",
        "PL/SQL RAISE_APPLICATION_ERROR is not supported.",
    ),
)


def _normalize_sql(sql: str) -> str:
    """Collapse whitespace runs to single spaces and trim leading/trailing whitespace."""
    return re.sub(r"\s+", " ", sql.strip())


def compute_source_hash(sql: str) -> str:
    """Return SHA-256 hex digest of normalized whitespace-trimmed SQL."""
    normalized = _normalize_sql(sql)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _strip_comments_and_literals(sql: str) -> str:
    """Remove SQL comments and replace single-quoted string literals with empty strings."""
    result: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        # Line comment --
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                i += 1
            result.append(" ")
        # Block comment /* ... */
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            result.append(" ")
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
            result.append("''")
        else:
            result.append(ch)
            i += 1
    return "".join(result)


def _dedupe_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _find_line_number(sql: str, pattern: str) -> int | None:
    match = re.search(pattern, sql, re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    return sql[: match.start()].count("\n") + 1


def _add_construct(
    constructs: list[UnsupportedConstruct],
    seen_codes: set[str],
    code: str,
    description: str,
    line: int | None = None,
    snippet: str | None = None,
) -> None:
    if code in seen_codes:
        return
    seen_codes.add(code)
    constructs.append(
        UnsupportedConstruct(
            code=code,
            description=description,
            line=line,
            snippet=snippet,
            severity="error",
        )
    )


def _detect_text_level_constructs(
    sql: str,
    stripped: str,
    constructs: list[UnsupportedConstruct],
    seen_codes: set[str],
) -> None:
    """Detect unsupported constructs reliably at the lexical/text level."""
    for code, pattern, desc in _PLSQL_PATTERNS:
        if re.search(pattern, stripped, re.IGNORECASE | re.DOTALL):
            _add_construct(
                constructs,
                seen_codes,
                code,
                desc,
                line=_find_line_number(sql, pattern),
            )

    if re.search(r"\bTRUNCATE\s+TABLE\b", stripped, re.IGNORECASE):
        _add_construct(
            constructs,
            seen_codes,
            "UNSUPPORTED_DDL_TRUNCATE",
            "DDL statement TRUNCATE is not supported.",
            line=_find_line_number(sql, r"\bTRUNCATE\b"),
        )

    if re.search(r"\(\s*\+\s*\)", stripped):
        _add_construct(
            constructs,
            seen_codes,
            "LEGACY_OUTER_JOIN",
            "Oracle legacy (+) outer join syntax is not supported; rewrite using ANSI LEFT/RIGHT JOIN.",
            line=_find_line_number(sql, r"\(\s*\+\s*\)"),
        )

    if re.search(r"\bROWNUM\b", stripped, re.IGNORECASE):
        _add_construct(
            constructs,
            seen_codes,
            "ORACLE_ROWNUM",
            "Oracle ROWNUM pseudocolumn is not supported; rewrite using ROW_NUMBER() or FETCH FIRST.",
            line=_find_line_number(sql, r"\bROWNUM\b"),
        )

    if re.search(r"@[A-Za-z_][A-Za-z0-9_$#.]*", stripped):
        _add_construct(
            constructs,
            seen_codes,
            "ORACLE_DBLINK",
            "Oracle database links (@dblink) are not supported.",
            line=_find_line_number(sql, r"@[A-Za-z_][A-Za-z0-9_$#.]*"),
        )

    if re.search(
        r"\bMODEL\b\s+(?:PARTITION\s+BY|DIMENSION\s+BY|MEASURES|RULES|RETURN|IGNORE\s+NAV|KEEP\s+NAV|UNIQUE\b)",
        stripped,
        re.IGNORECASE,
    ):
        _add_construct(
            constructs,
            seen_codes,
            "ORACLE_MODEL",
            "Oracle MODEL clause is not supported.",
            line=_find_line_number(sql, r"\bMODEL\b"),
        )

    if re.search(r"\bWITH\s+RECURSIVE\b", stripped, re.IGNORECASE):
        _add_construct(
            constructs,
            seen_codes,
            "RECURSIVE_WITH",
            "Recursive WITH / CTE is not supported.",
            line=_find_line_number(sql, r"\bWITH\s+RECURSIVE\b"),
        )


def _detect_ast_constructs(
    stmt: exp.Expression,
    constructs: list[UnsupportedConstruct],
    seen_codes: set[str],
) -> None:
    """Detect unsupported constructs from the SQLGlot AST."""
    if isinstance(stmt, exp.Command):
        _add_construct(
            constructs,
            seen_codes,
            "UNSUPPORTED_COMMAND",
            f"Unsupported or unparsed SQL command: {stmt.name or 'COMMAND'}.",
            snippet=stmt.sql(dialect="oracle")[:120],
        )

    for node_type, label in _DML_DDL_MAP:
        if isinstance(stmt, node_type):
            _add_construct(
                constructs,
                seen_codes,
                f"UNSUPPORTED_DML_DDL_{label}",
                f"{label} statements are not supported; only read-only SELECT reporting queries are allowed.",
            )

    if not isinstance(stmt, _SUPPORTED_ROOT_TYPES) and not any(
        isinstance(stmt, t) for t, _ in _DML_DDL_MAP
    ) and not isinstance(stmt, exp.Command):
        _add_construct(
            constructs,
            seen_codes,
            "UNSUPPORTED_STATEMENT_TYPE",
            f"Statement type {type(stmt).__name__} is not supported.",
        )

    if stmt.find(exp.Connect) is not None:
        _add_construct(
            constructs,
            seen_codes,
            "CONNECT_BY",
            "Oracle hierarchical queries (CONNECT BY / START WITH) are not supported.",
        )

    for col in stmt.find_all(exp.Column):
        col_name = (col.name or "").upper()
        if col_name == "LEVEL" and not col.table:
            _add_construct(
                constructs,
                seen_codes,
                "ORACLE_LEVEL",
                "Oracle hierarchical LEVEL pseudocolumn is not supported.",
            )
        elif col_name == "ROWNUM" and not col.table:
            _add_construct(
                constructs,
                seen_codes,
                "ORACLE_ROWNUM",
                "Oracle ROWNUM pseudocolumn is not supported.",
            )

    for fn in stmt.find_all(exp.Anonymous):
        if (fn.name or "").upper() == "SYS_CONNECT_BY_PATH":
            _add_construct(
                constructs,
                seen_codes,
                "SYS_CONNECT_BY_PATH",
                "Oracle SYS_CONNECT_BY_PATH function is not supported.",
            )

    if stmt.find(exp.Pivot) is not None:
        _add_construct(
            constructs,
            seen_codes,
            "ORACLE_PIVOT",
            "PIVOT / UNPIVOT clauses are not supported.",
        )

    if stmt.find(exp.MatchRecognize) is not None:
        _add_construct(
            constructs,
            seen_codes,
            "MATCH_RECOGNIZE",
            "MATCH_RECOGNIZE row pattern matching is not supported.",
        )

    for tbl in stmt.find_all(exp.Table):
        if "@" in (tbl.name or ""):
            _add_construct(
                constructs,
                seen_codes,
                "ORACLE_DBLINK",
                "Oracle database links (@dblink) are not supported.",
            )

    for with_node in stmt.find_all(exp.With):
        if with_node.args.get("recursive"):
            _add_construct(
                constructs,
                seen_codes,
                "RECURSIVE_WITH",
                "Recursive WITH / CTE is not supported.",
            )
        for cte in with_node.expressions:
            cte_name = (cte.alias_or_name or "").upper()
            if not cte_name:
                continue
            for ref in cte.this.find_all(exp.Table):
                if not ref.db and not ref.catalog and (ref.name or "").upper() == cte_name:
                    _add_construct(
                        constructs,
                        seen_codes,
                        "RECURSIVE_WITH",
                        f"Self-referencing recursive CTE '{cte_name}' is not supported.",
                    )


def _format_join_type(join: exp.Join) -> str:
    side = (join.side or "").upper()
    kind = (join.kind or "").upper()
    if side and kind:
        return f"{side} {kind}"
    if side:
        return side
    if kind:
        return kind
    if not join.args.get("on") and not join.args.get("using"):
        return "CROSS"
    return "INNER"


def _extract_dependencies(
    statements: list[exp.Expression],
) -> tuple[list[str], list[str], list[str], list[str], list[str], list[str]]:
    stmt_types: list[str] = []
    ctes: list[str] = []
    tables: list[str] = []
    columns: list[str] = []
    functions: list[str] = []
    joins: list[str] = []

    for stmt in statements:
        if isinstance(stmt, exp.Command):
            stmt_types.append((stmt.name or "COMMAND").upper())
        else:
            stmt_types.append(type(stmt).__name__.upper())

        stmt_ctes: set[str] = set()
        for cte in stmt.find_all(exp.CTE):
            alias = (cte.alias_or_name or "").upper()
            if alias:
                ctes.append(alias)
                stmt_ctes.add(alias)

        for tbl in stmt.find_all(exp.Table):
            parts = [p for p in (tbl.catalog, tbl.db, tbl.name) if p]
            if not parts:
                continue
            full_name = ".".join(p.upper() for p in parts)
            if not tbl.db and not tbl.catalog and full_name in stmt_ctes:
                continue
            tables.append(full_name)

        for col in stmt.find_all(exp.Column):
            if col.name:
                columns.append(col.name.upper())

        for fn in stmt.find_all(exp.Func):
            if isinstance(fn, exp.If) and isinstance(fn.parent, exp.Case):
                continue
            if isinstance(fn, exp.Anonymous):
                fn_name = (fn.name or "").upper()
            else:
                fn_name = (fn.sql_name() or type(fn).__name__).upper()
            if fn_name:
                functions.append(fn_name)

        for j in stmt.find_all(exp.Join):
            joins.append(_format_join_type(j))

    return (
        stmt_types,
        _dedupe_preserve_order(tables),
        _dedupe_preserve_order(columns),
        _dedupe_preserve_order(functions),
        joins,
        _dedupe_preserve_order(ctes),
    )


def parse_oracle_sql(sql: str) -> ParseResult:
    """Parse Oracle SQL, extract dependencies, and flag unsupported constructs."""
    normalized_sql = _normalize_sql(sql)
    source_hash = compute_source_hash(sql)
    constructs: list[UnsupportedConstruct] = []
    seen_codes: set[str] = set()
    warnings: list[str] = []

    if not normalized_sql:
        _add_construct(
            constructs,
            seen_codes,
            "EMPTY_SQL",
            "Input SQL is empty.",
        )
        return ParseResult(
            source_hash=source_hash,
            statement_count=0,
            unsupported_constructs=constructs,
            is_supported=False,
            normalized_sql=normalized_sql,
        )

    stripped = _strip_comments_and_literals(sql)
    _detect_text_level_constructs(sql, stripped, constructs, seen_codes)

    parsed_statements: list[exp.Expression] = []
    try:
        raw_parsed = sqlglot.parse(sql, read="oracle")
        parsed_statements = [stmt for stmt in raw_parsed if stmt is not None]
    except ParseError as exc:
        _add_construct(
            constructs,
            seen_codes,
            "PARSE_ERROR",
            f"Oracle SQL parse error: {exc}",
        )
    except Exception as exc:  # pragma: no cover - defensive fallback
        _add_construct(
            constructs,
            seen_codes,
            "PARSE_ERROR",
            f"Unexpected parser failure: {exc}",
        )

    statement_count = len(parsed_statements)
    if statement_count > 1:
        _add_construct(
            constructs,
            seen_codes,
            "MULTI_STATEMENT",
            f"Multi-statement scripts are not supported (found {statement_count} statements).",
        )
    elif statement_count == 0 and "PARSE_ERROR" not in seen_codes:
        _add_construct(
            constructs,
            seen_codes,
            "EMPTY_SQL",
            "No executable SQL statements found.",
        )

    for stmt in parsed_statements:
        _detect_ast_constructs(stmt, constructs, seen_codes)

    stmt_types, tables, columns, functions, joins, ctes = _extract_dependencies(
        parsed_statements
    )

    is_supported = not any(c.severity == "error" for c in constructs)
    return ParseResult(
        source_hash=source_hash,
        dialect="oracle",
        statement_count=statement_count,
        statement_types=stmt_types,
        tables=tables,
        columns=columns,
        functions=functions,
        joins=joins,
        ctes=ctes,
        unsupported_constructs=constructs,
        is_supported=is_supported,
        normalized_sql=normalized_sql,
        warnings=warnings,
    )
