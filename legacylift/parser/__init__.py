"""Oracle SQL parser and dependency extractor."""

from legacylift.parser.oracle_parser import compute_source_hash, parse_oracle_sql

__all__ = ["compute_source_hash", "parse_oracle_sql"]
