# `logistics-ops`

> Neuro-symbolic domain verification harness and local-first `FastMCP` server (`v0.1.0`).

## Architecture Overview
The system treats LLM outputs as untrusted hypotheses gated by `Pydantic v2` structural contracts and `Z3` SMT satisfiability proofs (`SAT` / `UNSAT` with `unsat_core()` diagnostics) before persisting state to embedded `DuckDB`.

```mermaid
flowchart LR
    Input[Unstructured Input] --> LLM[Local Ollama / MockTransport]
    LLM --> Schema[Pydantic v2 Contract Gate]
    Schema --> Solver[Z3 SMT Invariant Verifier]
    Solver -->|SAT| Store[(DuckDB Audit Store)]
    Solver -->|UNSAT + unsat_core| LLM
```

For detailed component specifications, see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/ENGINEERING_PROFILE.md](docs/ENGINEERING_PROFILE.md).

## Quickstart & Verification
```bash
uv venv && uv pip install -e ".[dev]"
.venv/bin/ruff check src tests
.venv/bin/mypy src tests --strict
.venv/bin/pytest -v -m "not integration"
```

## Limitations, Risks & Threat Model
- **Offline Mock vs. Live Stochastic Inference:** Offline CI suites (`-m "not integration"`) verify `Pydantic v2` boundary contracts, `Z3` solver soundness, and `DuckDB` persistence via deterministic `httpx.MockTransport` fixtures; live local `Ollama` inference remains probabilistic and may fail closed (`converged=False`) when `max_iters` is reached.
- **Bounded Domain Scope:** Formal proofs hold strictly within the modeled domain invariants and finite capacity/time assumptions; unmodeled external state transitions require explicit schema extensions.
- **Local-First Resource Envelope:** Designed for single-node/dual-node Linux workstations without external cloud dependencies; high-concurrency workloads require appropriate `DuckDB` connection locking.

## Governance & Traceability
Release history is tracked in [CHANGELOG.md](CHANGELOG.md) and synchronized with the cluster Single Source of Truth in [`spanskikh/spanskikh`](https://github.com/spanskikh/spanskikh).
