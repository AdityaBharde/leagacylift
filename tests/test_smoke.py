"""Smoke tests for Day 1 setup and core contracts."""

from legacylift import __version__
from legacylift.models import MigrationRecord, MigrationState, TargetDialect


def test_version_and_models():
    assert __version__ == "0.1.0"
    rec = MigrationRecord(
        migration_id="mig-001",
        name="smoke_test",
        source_sql="SELECT 1 FROM DUAL",
        source_hash="abc123",
        target_dialect=TargetDialect.PYSPARK,
    )
    assert rec.state == MigrationState.IMPORTED
    assert rec.human_reviewed is False
