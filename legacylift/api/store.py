"""Persistence store for LegacyLift AI migrations and immutable audit events.

Supports SQLite by default (``legacylift.db`` or ``:memory:`` for tests) and
PostgreSQL when ``LEGACYLIFT_DB_URL`` (or ``db_url``) starts with ``postgresql://``.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from legacylift.models import AuditEvent, MigrationRecord


def _normalize_sqlite_path(db_url: str) -> str:
    if db_url.startswith("sqlite:///"):
        return db_url[len("sqlite:///") :]
    return db_url


class MigrationStore:
    """Thread-safe persistence layer for ``MigrationRecord`` and ``AuditEvent``."""

    def __init__(self, db_url: str | None = None) -> None:
        resolved = db_url or os.getenv("LEGACYLIFT_DB_URL") or "legacylift.db"
        self.db_url = resolved
        self.is_postgres = resolved.startswith("postgresql://") or resolved.startswith(
            "postgres://"
        )
        self._lock = threading.RLock()
        self._pg_conn: Any = None
        self._sqlite_conn: sqlite3.Connection | None = None

        if self.is_postgres:
            import psycopg

            self._pg_conn = psycopg.connect(resolved, autocommit=True)
        else:
            sqlite_path = _normalize_sqlite_path(resolved)
            self._sqlite_conn = sqlite3.connect(sqlite_path, check_same_thread=False)
            self._sqlite_conn.row_factory = sqlite3.Row

        self._init_schema()

    @property
    def backend_name(self) -> str:
        return "postgresql" if self.is_postgres else "sqlite"

    @property
    def _ph(self) -> str:
        return "%s" if self.is_postgres else "?"

    def _init_schema(self) -> None:
        with self._lock:
            if self.is_postgres:
                with self._pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS migrations (
                            migration_id TEXT PRIMARY KEY,
                            name TEXT NOT NULL,
                            source_hash TEXT NOT NULL,
                            target_dialect TEXT NOT NULL,
                            state TEXT NOT NULL,
                            record_json TEXT NOT NULL,
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS audit_events (
                            seq BIGSERIAL PRIMARY KEY,
                            event_id TEXT UNIQUE NOT NULL,
                            migration_id TEXT NOT NULL,
                            actor TEXT NOT NULL,
                            action TEXT NOT NULL,
                            from_state TEXT,
                            to_state TEXT,
                            details_json TEXT NOT NULL,
                            created_at TEXT NOT NULL
                        )
                        """
                    )
                    cur.execute(
                        """
                        CREATE INDEX IF NOT EXISTS idx_audit_migration
                        ON audit_events (migration_id, seq)
                        """
                    )
            else:
                assert self._sqlite_conn is not None
                cur = self._sqlite_conn.cursor()
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS migrations (
                        migration_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        source_hash TEXT NOT NULL,
                        target_dialect TEXT NOT NULL,
                        state TEXT NOT NULL,
                        record_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS audit_events (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_id TEXT UNIQUE NOT NULL,
                        migration_id TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        action TEXT NOT NULL,
                        from_state TEXT,
                        to_state TEXT,
                        details_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_audit_migration
                    ON audit_events (migration_id, seq)
                    """
                )
                self._sqlite_conn.commit()

    def save_migration(self, record: MigrationRecord) -> MigrationRecord:
        """Insert or update a ``MigrationRecord``, refreshing ``updated_at``."""
        record.updated_at = datetime.now(timezone.utc)
        record_json = record.model_dump_json()
        ph = self._ph
        params = (
            record.migration_id,
            record.name,
            record.source_hash,
            record.target_dialect.value,
            record.state.value,
            record_json,
            record.created_at.isoformat(),
            record.updated_at.isoformat(),
        )
        sql = f"""
            INSERT INTO migrations (
                migration_id, name, source_hash, target_dialect, state,
                record_json, created_at, updated_at
            ) VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
            ON CONFLICT(migration_id) DO UPDATE SET
                name = excluded.name,
                source_hash = excluded.source_hash,
                target_dialect = excluded.target_dialect,
                state = excluded.state,
                record_json = excluded.record_json,
                updated_at = excluded.updated_at
        """
        with self._lock:
            if self.is_postgres:
                with self._pg_conn.cursor() as cur:
                    cur.execute(sql, params)
            else:
                assert self._sqlite_conn is not None
                self._sqlite_conn.execute(sql, params)
                self._sqlite_conn.commit()
        return record

    def get_migration(self, migration_id: str) -> MigrationRecord | None:
        """Fetch a ``MigrationRecord`` by ID, or ``None`` if not found."""
        ph = self._ph
        sql = f"SELECT record_json FROM migrations WHERE migration_id = {ph}"
        with self._lock:
            if self.is_postgres:
                with self._pg_conn.cursor() as cur:
                    cur.execute(sql, (migration_id,))
                    row = cur.fetchone()
                    if row is None:
                        return None
                    return MigrationRecord.model_validate_json(row[0])
            else:
                assert self._sqlite_conn is not None
                row = self._sqlite_conn.execute(sql, (migration_id,)).fetchone()
                if row is None:
                    return None
                return MigrationRecord.model_validate_json(row["record_json"])

    def list_migrations(self) -> list[MigrationRecord]:
        """Return all stored migrations ordered by creation time descending."""
        sql = "SELECT record_json FROM migrations ORDER BY created_at DESC"
        with self._lock:
            if self.is_postgres:
                with self._pg_conn.cursor() as cur:
                    cur.execute(sql)
                    rows = cur.fetchall()
                    return [MigrationRecord.model_validate_json(r[0]) for r in rows]
            else:
                assert self._sqlite_conn is not None
                rows = self._sqlite_conn.execute(sql).fetchall()
                return [MigrationRecord.model_validate_json(r["record_json"]) for r in rows]

    def append_audit_event(self, event: AuditEvent) -> AuditEvent:
        """Append an immutable audit event for a migration."""
        import json

        ph = self._ph
        params = (
            event.event_id,
            event.migration_id,
            event.actor,
            event.action,
            event.from_state.value if event.from_state else None,
            event.to_state.value if event.to_state else None,
            json.dumps(event.details),
            event.created_at.isoformat(),
        )
        sql = f"""
            INSERT INTO audit_events (
                event_id, migration_id, actor, action, from_state,
                to_state, details_json, created_at
            ) VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
        """
        with self._lock:
            if self.is_postgres:
                with self._pg_conn.cursor() as cur:
                    cur.execute(sql, params)
            else:
                assert self._sqlite_conn is not None
                self._sqlite_conn.execute(sql, params)
                self._sqlite_conn.commit()
        return event

    def get_audit_events(self, migration_id: str) -> list[AuditEvent]:
        """Return chronological audit events for ``migration_id``."""
        import json

        ph = self._ph
        sql = f"""
            SELECT event_id, migration_id, actor, action, from_state,
                   to_state, details_json, created_at
            FROM audit_events
            WHERE migration_id = {ph}
            ORDER BY seq ASC
        """
        with self._lock:
            if self.is_postgres:
                with self._pg_conn.cursor() as cur:
                    cur.execute(sql, (migration_id,))
                    rows = cur.fetchall()
            else:
                assert self._sqlite_conn is not None
                rows = self._sqlite_conn.execute(sql, (migration_id,)).fetchall()

        events: list[AuditEvent] = []
        for r in rows:
            if self.is_postgres:
                event_id, mig_id, actor, action, from_st, to_st, details_json, created_at = r
            else:
                event_id = r["event_id"]
                mig_id = r["migration_id"]
                actor = r["actor"]
                action = r["action"]
                from_st = r["from_state"]
                to_st = r["to_state"]
                details_json = r["details_json"]
                created_at = r["created_at"]
            events.append(
                AuditEvent(
                    event_id=event_id,
                    migration_id=mig_id,
                    actor=actor,
                    action=action,
                    from_state=from_st,
                    to_state=to_st,
                    details=json.loads(details_json),
                    created_at=datetime.fromisoformat(created_at),
                )
            )
        return events

    def close(self) -> None:
        with self._lock:
            if self._sqlite_conn is not None:
                self._sqlite_conn.close()
                self._sqlite_conn = None
            if self._pg_conn is not None:
                self._pg_conn.close()
                self._pg_conn = None
