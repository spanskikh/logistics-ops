# Changelog

All notable changes to `logistics-ops` are documented in this file.

## [0.2.0] - 2026-11-29
### Added
- **FEAT-003:** Implemented deterministic token/Levenshtein and `CEGIS`-backed semantic ASN receiving reconciliation (`reconcile_receiving_asn`) with exact quantity conservation and `SLOTTED` / `HOLD_DISCREPANCY` FSM event synthesis (`warehouse.py`).
- **FEAT-004:** Implemented `Z3` SMT warehouse slotting verifier (`verify_slotting_z3`), deterministic lexicographic `z3.Optimize()` synthesizer (`synthesize_optimal_slotting`), and bounded `CEGIS` repair loop (`run_slotting_cegis`) enforcing thermal, weight/volume, chemical-food, and fragile-heavy invariants.

### Fixed
- Enforced strict per-SKU lexicographic tie-breaking (`opt.set("priority", "lex")`) in `synthesize_optimal_slotting` after property-based tests uncovered symmetric bin-swap tie non-determinism across repeated calls.

### Verification Evidence
- Static & Hygiene Gates: `ruff check src tests` (`0` errors), `mypy src tests --strict` (`0` issues across `14` files).
- Offline Test & Property Suite: `pytest -v -m "not integration"` (`354` passed in `7.13s`, including `@seed`-deterministic `Hypothesis` Z3 soundness oracles and `httpx.MockTransport` CEGIS self-repair trajectories).

## [0.1.0] - 2026-11-29
### Added
- **CR-001:** Initialized private repository skeleton, `Pydantic v2` / `Z3` / `DuckDB` / `FastMCP` dependency baseline, and local hygiene/documentation quality gates.
- **FEAT-001:** Implemented immutable `Pydantic v2` core domain models (`models.py`) and pure deterministic 14-state Order Lifecycle DAG FSM with idempotent `event_id` deduplication (`fsm.py`).
- **FEAT-002:** Implemented thread-safe append-only `DuckDBAuditStore` (`store.py`) and bounded `CEGISOrchestrator` with fail-closed `ESCALATED_MANUAL` exit (`cegis.py`).

### Verification Evidence
- Static & Hygiene Gates: `ruff check src tests` (`0` errors), `mypy src tests --strict` (`0` issues across `12` files).
- Offline Test & Property Suite: `pytest -v -m "not integration"` (`324` passed in `3.85s`, including seeded `Hypothesis` FSM sequences, 20-worker `DuckDB` concurrency tests, and `httpx.MockTransport` CEGIS repair loops).
