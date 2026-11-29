# Architecture — `logistics-ops`

## 1. System Boundaries
- **Semantic Layer (`httpx` / `Ollama`):** Parses unstructured domain inputs into candidate JSON structures.
- **Symbolic Layer (`Pydantic v2` + `Z3`):** Enforces type invariants, finite state transitions, and SMT arithmetic/logical constraints, emitting `unsat_core()` diagnostics on rejection.
- **Persistence & Protocol Layer (`DuckDB` + `FastMCP`):** Records append-only verification verdicts and exposes deterministic tools over `stdio` JSON-RPC.

## 2. Verification Flow
```mermaid
sequenceDiagram
    participant Client as MCP Client / CLI
    participant Pipe as Orchestrator
    participant Gate as Pydantic + Z3 Gate
    participant DB as DuckDB Audit Log

    Client->>Pipe: Submit domain payload
    Pipe->>Gate: Validate schema & SMT invariants
    alt SAT
        Gate-->>Pipe: Verified model
        Pipe->>DB: Persist audit record
        Pipe-->>Client: Return SAT verdict
    else UNSAT
        Gate-->>Pipe: Return unsat_core() counterexample
        Pipe-->>Client: Fail closed or trigger CEGIS repair
    end