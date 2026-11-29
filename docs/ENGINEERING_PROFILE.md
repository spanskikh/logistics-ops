# Engineering Profile — `project-name`

> **Architectural Role:** Neuro-Symbolic Domain Verification & MCP Service (`v0.1.0` Baseline)

## 1. Concepts and Theories
- **Neuro-Symbolic Verification & Bounded Model Checking:** Treats probabilistic LLM outputs as untrusted hypotheses gated by formal SMT (`Z3`) satisfiability (`SAT` / `UNSAT`) proofs and `unsat_core()` diagnostics before state mutation.
- **Design by Contract (DbC) & Type-Driven Invariants:** Enforces strict structural pre-/post-conditions via `Pydantic v2` schemas paired with domain-specific arithmetic, logical, and state-transition invariants.
- **Counterexample-Guided Inductive Synthesis (`CEGIS`):** Iteratively feeds minimal `Z3` counterexamples back into constrained regeneration loops, failing closed (`converged=False`) when bounds are exceeded.
- **Software Supply-Chain & Governance Hygiene:** Enforces deterministic `CycloneDX` SBOM reproducibility, automated documentation drift checks, and zero-PII/host-path leak prevention.

## 2. Frameworks and Libraries
| Layer | Technology | Version / Spec | Role in `project-name` |
| :--- | :--- | :--- | :--- |
| **Formal Solver** | `z3-solver` | `>=4.13.0` | Proves domain invariants (`SAT` vs `UNSAT`) and extracts minimal `unsat_core()` explanations. |
| **Data & Contracts** | `pydantic` | `>=2.9.0` (v2) | Strict boundary validation, immutable domain primitives, and structured JSON schemas. |
| **Agent Protocol** | `fastmcp` | `>=2.0.0` | Exposes deterministic verification and orchestration tools over JSON-RPC `stdio` transport. |
| **Analytical Store** | `duckdb` | `>=1.1.0` | Thread-safe embedded audit log and evaluation telemetry persistence without server overhead. |
| **HTTP & Local LLM** | `httpx` | `>=0.28.0` | Async/sync client for local `Ollama` structured inference and `MockTransport` CI testing. |
| **Test & Static QA** | `pytest`, `hypothesis`, `mypy`, `ruff` | Python `>=3.12` | Unit/property/contract test execution, `--strict` static type checking, lint enforcement. |

## 3. Dev Tools and Environment
- **Workstation & Container Runtime:** Linux desktop (`Kernel 6.18+`, Python `>=3.12`, AVX2 workstation profile) for offline local-first execution, paired with non-root `python:3.12-slim` Docker packaging.
- **Local Inference & Storage:** Local `Ollama` runtime (`OLLAMA_URL`, default `http://127.0.0.1:11434`) for offline LLM synthesis and rubric checks; embedded thread-safe `DuckDB` for append-only audit trails.
- **Packaging & Tooling:** PEP 517 `setuptools>=68` (`setuptools.build_meta`), `pyproject.toml` `src/` layout, `Mermaid` architecture diagrams, `git` branch-per-CR workflow (`--no-ff`), and `agy` CLI (`FastMCP`-native).
- **CI/CD & Artifact Pipeline:** GitHub Actions (`.github/workflows/ci.yml`, enabled only upon public release) running `ruff check src tests`, `mypy src tests --strict`, `pytest -v -m "not integration"`, and PEP 610-sanitized `CycloneDX` SBOM verification.

## 4. Processes and Procedures
- **Private-First Release & Hygiene Gate:** New repositories are developed and verified locally without GitHub Actions; CI and public visibility are enabled only after passing static, property, and hygiene gates (`tests/test_release_hygiene.py`, `tests/test_docs_quality.py`).
- **Zero-Trust LLM Boundary:** Any LLM-generated proposal is treated strictly as an untrusted candidate and must pass `Pydantic v2` schema validation plus `Z3` symbolic verification prior to commit.
- **Change Request (`CR`) & `CAPA` Traceability:** All features, defects (`BUG-XXX`), and preventive rules (`CAPA-XXX`) synchronize across `CHANGELOG.md`, `docs/ARCHITECTURE.md`, and the cluster SSoT (`spanskikh/spanskikh`).

## 5. Test Approach, Tools, Environment & Metrics
- **Verification Pyramid:**
  1. *Static & Hygiene Gates:* `ruff check src tests` (`0` errors), `mypy src tests --strict` (`0` issues), `tests/test_release_hygiene.py` (generic host-path/secret leak detection), and `tests/test_docs_quality.py` (full-tree `*.py`/`*.md` Cyrillic and formatting checks).
  2. *Formal, Property & CEGIS Oracles:* `Z3` invariant proofs with `unsat_core()` diagnostics, `Hypothesis` property-based fuzzing across domain boundary cases, and `httpx.MockTransport` deterministic `CEGIS` loop verification.
  3. *MCP `stdio` & Supply-Chain Gates:* Real `FastMCP` `stdio` JSON-RPC contract tests, deterministic two-run `CycloneDX` SBOM reproducibility, and `@pytest.mark.integration` live local `Ollama` checks.
- **Empirical Baseline Metrics (`v0.1.0`):**
  - **Offline Fast Suite (`pytest -v -m "not integration"`):** Initial baseline pending `v0.1.0` implementation (`0` `ruff` errors, `0` `mypy --strict` issues).
  - **Z3 False `SAT` Escape Rate:** `0.0%` target across property-based and adversarial test suites.
  - **Supply Chain:** `100%` deterministic two-run `CycloneDX` SBOM reproducibility with zero host-path leakage.