# Changelog

All notable changes to `logistics-ops` are documented in this file.

## [2.2.0] - 2026-12-18 — CR-053: Product end-user workflow UIs, Z3 guards, read-only DuckDB reporting & 6-repo executive rollup (FEAT-034..037)
### Objective & Risk Mitigated
- **Traceability:** Change Request `CR-053` (`CAPA-025`).
- **Summary:** Product end-user workflow UIs, Z3 guards, read-only DuckDB reporting & 6-repo executive rollup (FEAT-034..037)

## [2.1.0] - 2026-12-14 — CR-050: Manifest-Driven Cluster Version & 28-Tool Contract Sync (`CAPA-026`, `CAPA-025`)
### Objective & Risk Mitigated
- **Closed Residual Risk:** Migrated `tests/test_sbom_and_contracts.py` from its legacy 5-service / `23`-tool static allowlist to stdlib-only dynamic `spanskikh/cluster_manifest.json` resolution across all `6` non-governance services (`28` disjoint tools including `telemetry-ops`) paired with a forward-compatible SemVer-floor standalone CI fallback and `@*.tool` AST decorator extraction, eliminating `sandbox-init` version lock-in and future `CAPA-025` minor-bump cascades.
- **Traceability:** Change Request `CR-050` (`CAPA-026`, `CAPA-025`, `CAPA-020`, `CAPA-022`).

### Added & Changed
- `tests/test_sbom_and_contracts.py`: Upgraded to unified `CAPA-026` stdlib manifest loader (`_load_cluster_manifest_with_source`, `_parse_semver`, `_assert_version_compatible`, `_extract_mcp_tool_names` `@*.tool` decorator fallback, `6`-service / `28`-tool `_FALLBACK_MANIFEST` synced to `CR-050` floors) and added `@pytest.mark.ac("AC-01".."AC-03")` contract, fallback-floor, decorator AST, and fail-closed tests while preserving live `FastMCP` `10`-tool client, offline demo, and SBOM sanitizer tests.
- `pyproject.toml`, `src/logistics_ops/__init__.py`, & `CHANGELOG.md`: Registered `"ac: acceptance criteria traceability marker"` and synchronized `CAPA-025` minor bump `2.0.0 -> 2.1.0`.

### Verification Evidence
- Static & Hygiene Gates: `ruff check src tests` (`0` errors), `mypy --strict src tests` (`0` issues).
- Offline Test & Property Suite: `pytest -v -m "not integration"` (`435 passed, 1 deselected`, `EXIT_CODE: 0`).

## [2.0.0] - 2026-12-13 — CR-045: Multi-Domain Logistics Architecture (Warehouse, Expedition, SCM & Common Core)
### Added & Changed
- **CR-045 (P1 — Common Core & Bounded Domain Engines):** Extracted fixed-point physical units, GS1 `SSCC-18`/`GTIN-14` validators, strict `Pydantic v2` models, and tracked `Z3` `QF_LIA` solver utilities into `src/logistics_ops/core/`, and implemented bounded domain engines for **Warehouse** (`domains/warehouse/`), **Expedition** (`domains/expedition/`), and **SCM** (`domains/scm/`) plus unified `DuckDB` cross-domain rollups (`analytics/cross_domain.py`).
- **CR-045 (P2 & P3 — Formal Z3 Invariants & 10 Disjoint MCP Tools):** Encoded `LOG-WH-01..04`, `LOG-EXP-01..04`, and `LOG-SCM-01..04` with `assert_and_track()` `unsat_core()` diagnostics, preserved all `7` `v1.0.0` `FastMCP` `stdio` tools untouched, and added `3` disjoint read-only domain tools (`logistics_verify_warehouse_flow`, `logistics_verify_expedition_manifest`, `logistics_verify_scm_plan` -> `10` tools total).

### Verification Evidence
- Static & Hygiene Gates: `ruff check .` (`0` errors), `mypy --strict src tests` (`0` issues), `uv lock --offline` synced to `2.0.0`.
- Offline Test & Property Suite: `pytest -v -m "not integration"` (`432 passed`, including `test_v2_domains.py` Z3 `SAT`/`UNSAT` `unsat_core` checks, `DuckDB` rollups, `10`-tool `FastMCP` contracts, and `Hypothesis` property invariants).

## [1.0.0] - 2026-11-29 — CR-035 (`FEAT-013`): 6-Repository Cluster Promotion & `v1.0.0` Baseline Freeze
### Added & Changed
- **CR-035 (`FEAT-013`, `CAPA-011`, `CAPA-018`):** Promoted public `spanskikh/logistics-ops` as the 5th product member (`E1`) of the 6-repository `spanskikh` neuro-symbolic verification cluster (`19` disjoint `FastMCP` `stdio` tools, Hop 5 in `sandbox_init.orchestrator`, `UAT-6` & 30-case adversarial gate coverage, `rhino` `db_ram_gb=1, reserve_gb=3` budget allocation), synchronized `[project].version = "1.0.0"` and `logistics_ops.__version__ = "1.0.0"`, and aligned `README.md`, `docs/ARCHITECTURE.md`, `docs/ENGINEERING_PROFILE.md`, and `docs/PRODUCT_ROADMAP.md` to `v1.0.0` (retaining `LOG-FEAT-001..008` and `CAPA-018` 7-pillar Goal-Traceability).

### Verification Evidence
- Static & Hygiene Gates: `ruff check src tests` (`0` errors), `mypy src tests --strict` (`0` issues), `sandbox_init.release_audit --all-repos --target-version 1.0.0 --check-sdlc --require-symlinks --check-compliance-doc --check-goals` (`passed=True`, `violations=0`).
- Offline Test & Property Suite: `pytest -v -m "not integration"` (`425 passed, 1 deselected`: unit, `@seed`-deterministic `Hypothesis` soundness oracles, `httpx.MockTransport` CEGIS repair loops, `FastMCP` 7-tool contracts, 5-product `19`-tool `CLUSTER_CONTRACTS` & SBOM reproducibility, hygiene & doc quality gates).

## [0.4.0] - 2026-11-29
### Added
- **LOG-FEAT-007:** Implemented multi-leg linehaul & 320-PUDO network model, `Z3` SMT route verifier (`verify_route_z3`), lexicographic `z3.Optimize()` pathfinder (`synthesize_optimal_route`), disruption `CEGIS` re-planner (`run_route_cegis`), and idempotent partner webhook processor (`apply_partner_webhook_batch`) covering forward COD delivery and reverse returns (`routing.py`).
- **LOG-FEAT-008:** Implemented `FastMCP` `stdio` JSON-RPC server (`create_mcp_server`, `main` with `--offline-demo`), PEP 610-sanitized CycloneDX SBOM verifier (`sbom.py`), standalone Docker/Compose packaging, cluster-parity scripts (`run_logged.sh`, `run_integration.sh`, `publish_to_github.sh`), 7-pillar Goal-Traceability (`README.md`, `docs/ENGINEERING_PROFILE.md`), and fail-closed end-to-end 3-node order orchestration (`run_end_to_end_order_pipeline`) with unified `DuckDBAuditStore` audit trails (`mcp_server.py`).

### Fixed
- Fixed a Z3 assumption-label collision in `verify_route_z3` (`routing.py`) uncovered by property-based tests where reusing `CYCLE_DETECTED:<hub>` across self-loop and multi-leg acyclicity constraints dropped the `z3.Distinct` multi-hop cycle check (`0.0%` false-`SAT` verified).
- Anonymized all carrier and domain fixtures (`NORDIC-LH`, `ALPINE-FREIGHT`, `EURO-PARCEL`, `build_default_carrier_network`) and synchronized package version to `0.4.0` across `pyproject.toml` and `logistics_ops.__version__`.

### Verification Evidence
- Static & Hygiene Gates: `ruff check src tests` (`0` errors), `mypy src tests --strict` (`0` issues), `sandbox_init.release_audit --target-version 0.4.0 --check-goals` (`passed=True`, `violations=0`).
- Offline Test & Property Suite: `pytest -v -m "not integration"` (unit, `@seed`-deterministic `Hypothesis` soundness oracles, `httpx.MockTransport` CEGIS repair loops, `FastMCP` 7-tool contracts, `rhino` cluster budget & SBOM reproducibility, hygiene & doc quality gates).

## [0.3.0] - 2026-11-29
### Added
- **LOG-FEAT-005:** Implemented authoritative `HSTaxonomyEntry` registry (`DEFAULT_HS_TAXONOMY`) and deterministic + `CEGIS`-backed HS/TARIC taxonomy mapper (`map_customs_taxonomy`, `run_customs_mapping_cegis`) with attribute extraction and hallucinated tariff rejection (`UNKNOWN_HS_CODE:*`) (`customs.py`).
- **LOG-FEAT-006:** Implemented exact `Decimal`/`z3.RealVal` customs compliance verifier (`verify_customs_z3`) enforcing exact 100% textile fiber sums, lithium battery `Wh`/UN code limits, destination embargoes, mandatory export licenses, and *de minimis* caps wired to `OrderLifecycleFSM` (`CUSTOMS_CLEARED` / `HOLD_CUSTOMS`) and `DuckDBAuditStore`.

### Verification Evidence
- Static & Hygiene Gates: `ruff check src tests` (`0` errors), `mypy src tests --strict` (`0` issues across `16` files).
- Offline Test & Property Suite: `pytest -v -m "not integration"` (`385` passed in `8.11s`, including `31` new customs tests, `@seed`-deterministic `Hypothesis` regulatory soundness oracles, and `httpx.MockTransport` CEGIS hallucination-repair trajectories).

## [0.2.0] - 2026-11-29
### Added
- **LOG-FEAT-003:** Implemented deterministic token/Levenshtein and `CEGIS`-backed semantic ASN receiving reconciliation (`reconcile_receiving_asn`) with exact quantity conservation and `SLOTTED` / `HOLD_DISCREPANCY` FSM event synthesis (`warehouse.py`).
- **LOG-FEAT-004:** Implemented `Z3` SMT warehouse slotting verifier (`verify_slotting_z3`), deterministic lexicographic `z3.Optimize()` synthesizer (`synthesize_optimal_slotting`), and bounded `CEGIS` repair loop (`run_slotting_cegis`) enforcing thermal, weight/volume, chemical-food, and fragile-heavy invariants.

### Fixed
- Enforced strict per-SKU lexicographic tie-breaking (`opt.set("priority", "lex")`) in `synthesize_optimal_slotting` after property-based tests uncovered symmetric bin-swap tie non-determinism across repeated calls.

### Verification Evidence
- Static & Hygiene Gates: `ruff check src tests` (`0` errors), `mypy src tests --strict` (`0` issues across `14` files).
- Offline Test & Property Suite: `pytest -v -m "not integration"` (`354` passed in `7.13s`, including `@seed`-deterministic `Hypothesis` Z3 soundness oracles and `httpx.MockTransport` CEGIS self-repair trajectories).

## [0.1.0] - 2026-11-29
### Added
- **LOG-CR-001:** Initialized private repository skeleton, `Pydantic v2` / `Z3` / `DuckDB` / `FastMCP` dependency baseline, and local hygiene/documentation quality gates.
- **LOG-FEAT-001:** Implemented immutable `Pydantic v2` core domain models (`models.py`) and pure deterministic 14-state Order Lifecycle DAG FSM with idempotent `event_id` deduplication (`fsm.py`).
- **LOG-FEAT-002:** Implemented thread-safe append-only `DuckDBAuditStore` (`store.py`) and bounded `CEGISOrchestrator` with fail-closed `ESCALATED_MANUAL` exit (`cegis.py`).

### Verification Evidence
- Static & Hygiene Gates: `ruff check src tests` (`0` errors), `mypy src tests --strict` (`0` issues across `12` files).
- Offline Test & Property Suite: `pytest -v -m "not integration"` (`324` passed in `3.85s`, including seeded `Hypothesis` FSM sequences, 20-worker `DuckDB` concurrency tests, and `httpx.MockTransport` CEGIS repair loops).
