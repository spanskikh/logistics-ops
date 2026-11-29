# Changelog

All notable changes to `logistics-ops` are documented in this file.

## [0.1.0] - 2026-11-29
### Added
- **CR-001:** Initialized private repository skeleton, `Pydantic v2` / `Z3` / `DuckDB` / `FastMCP` dependency baseline, and local hygiene/documentation quality gates.

### Verification Evidence
- Static & Hygiene Gates: `ruff check src tests` (`0` errors), `mypy src tests --strict` (`0` issues), `pytest tests/test_docs_quality.py tests/test_release_hygiene.py -v` (`passed`).