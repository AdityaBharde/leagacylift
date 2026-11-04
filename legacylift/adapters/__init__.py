"""Execution adapters for LegacyLift AI."""

from legacylift.adapters.base import BaseExecutionAdapter, ReadOnlyViolationError
from legacylift.adapters.duckdb_oracle_emulator import OracleEmulatorAdapter
from legacylift.adapters.target_adapters import (
    BigQueryEmulatorAdapter,
    PySparkTargetAdapter,
    get_target_adapter,
)

__all__ = [
    "BaseExecutionAdapter",
    "BigQueryEmulatorAdapter",
    "OracleEmulatorAdapter",
    "PySparkTargetAdapter",
    "ReadOnlyViolationError",
    "get_target_adapter",
]
