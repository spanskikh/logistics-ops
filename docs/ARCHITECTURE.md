# Architecture — `logistics-ops`

> **Release Scope:** `v0.1.0` Walking Skeleton (Core Domain Spine, Order Lifecycle FSM, DuckDB Audit Store, Bounded CEGIS Harness)  
> **Reference Documents:** [PRODUCT_ROADMAP.md](PRODUCT_ROADMAP.md) · [ENGINEERING_PROFILE.md](ENGINEERING_PROFILE.md)

---

## 1. System Boundaries

- **Semantic Layer (`httpx` / Local `Ollama` / `MockTransport`):** Translates unstructured domain inputs into candidate JSON proposals. Treated strictly as an untrusted hypothesis generator.
- **Symbolic Layer (`Pydantic v2` + Order Lifecycle FSM + `Z3`):** Enforces immutable boundary schemas (`frozen=True`, `extra="forbid"`), finite numeric invariants, ISO country/currency codes, deterministic state transitions, and SMT satisfiability proofs with minimal `unsat_core()` counterexamples.
- **Persistence & Protocol Layer (`DuckDB` + `FastMCP`):** Serializes append-only audit verdicts in embedded `DuckDB` behind `threading.Lock` (with `asyncio.to_thread` async wrappers) and exposes verified operations over `stdio` JSON-RPC in subsequent releases.

---

## 2. Package Layout (`v0.1.0`)

```text
src/logistics_ops/
├── __init__.py    # Public v0.1.0 domain, FSM, store, and CEGIS exports
├── models.py      # Immutable Pydantic v2 domain models, enums, ISO & hash helpers
├── fsm.py         # Pure deterministic Order Lifecycle FSM & idempotent event replay
├── store.py       # Thread-safe append-only DuckDB audit store (sync + asyncio.to_thread)
└── cegis.py       # Bounded CEGIS orchestrator & httpx/Ollama proposal client protocol
```

| Module | Feature | Responsibility | Concurrency & Purity Contract |
| :--- | :--- | :--- | :--- |
| `models.py` | `FEAT-001` | Canonical order, parcel, money, event, and audit contracts | Pure immutable value objects (`frozen=True`, `extra="forbid"`) |
| `fsm.py` | `FEAT-001` | Directed acyclic Order Lifecycle FSM & duplicate `event_id` guard | Pure side-effect-free transition functions returning new snapshots |
| `store.py` | `FEAT-002` | Append-only `DuckDB` ledger with monotonic `(trace_id, iteration)` key | `threading.Lock` critical sections + `asyncio.to_thread` wrappers |
| `cegis.py` | `FEAT-002` | Bounded `max_iters` repair loop with fail-closed `ESCALATED_MANUAL` exit | Async `httpx` client abstraction; never mutates state on `UNSAT` |

---

## 3. Order Lifecycle FSM (`FEAT-001`)

The Order Lifecycle FSM is a strict Directed Acyclic Graph (DAG) covering forward fulfillment, exception holds, asynchronous COD settlement, cancellation prior to dispatch, and reverse return flows. Duplicate `event_id` replays for the same `order_id` return an idempotent no-op (`applied=False`, `deduplicated=True`), while illegal transitions, terminal-state mutations, and cross-order events raise structured `FSMTransitionError` exceptions.

### 3.1 Transition Table (Forward, Hold, Cancellation & Reverse/Return Flows)

| Current State | Flow Segment | Allowed Target States | Guard & Operational Semantics |
| :--- | :--- | :--- | :--- |
| `CREATED` | Forward | `ASN_RECEIVED`, `CANCELLED` | Order registered; awaits inbound ASN or pre-receipt cancellation. |
| `ASN_RECEIVED` | Forward | `SLOTTED`, `HOLD_DISCREPANCY`, `CANCELLED` | Receiving passed to slotting, held on ASN variance, or cancelled. |
| `HOLD_DISCREPANCY` | Exception Hold | `SLOTTED`, `RETURN_INITIATED`, `CANCELLED` | Variance resolved to slotting, rejected to sender, or cancelled. |
| `SLOTTED` | Forward | `CUSTOMS_CLEARED`, `HOLD_CUSTOMS`, `CANCELLED` | Stored in verified bin; must clear customs before linehaul dispatch. |
| `HOLD_CUSTOMS` | Exception Hold | `CUSTOMS_CLEARED`, `RETURN_INITIATED`, `CANCELLED` | Compliance remediated, returned to shipper, or cancelled. |
| `CUSTOMS_CLEARED` | Forward | `LINEHAUL_IN_TRANSIT`, `CANCELLED` | Export/import gate passed; ready for carrier handover or cancellation. |
| `LINEHAUL_IN_TRANSIT` | Forward | `AT_PUDO`, `RETURN_INITIATED` | Active linehaul transit; arrives at PUDO or diverts into return flow. |
| `AT_PUDO` | Forward | `DELIVERED`, `COD_COLLECTED`, `RETURN_INITIATED` | Parcel ready for pickup, atomic COD handover, or unclaimed return. |
| `DELIVERED` | Forward | `COD_COLLECTED`, `RETURN_INITIATED` | Handed to recipient; accepts async COD settlement or post-delivery return. |
| `COD_COLLECTED` | Forward | `RETURN_INITIATED` | Cash settlement confirmed; customer may still open reverse return. |
| `RETURN_INITIATED` | Reverse / Return | `RETURN_IN_TRANSIT` | Return authorization issued; awaits reverse carrier scan. |
| `RETURN_IN_TRANSIT` | Reverse / Return | `RETURN_RECEIVED` | Parcel in reverse transit back to fulfillment/returns hub. |
| `RETURN_RECEIVED` | Terminal | *(none)* | Reverse logistics closed at hub; further transitions raise `TERMINAL_STATE`. |
| `CANCELLED` | Terminal | *(none)* | Order voided before linehaul; further transitions raise `TERMINAL_STATE`. |

### 3.2 Order Lifecycle State Diagram

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> ASN_RECEIVED
    CREATED --> CANCELLED

    ASN_RECEIVED --> SLOTTED
    ASN_RECEIVED --> HOLD_DISCREPANCY
    ASN_RECEIVED --> CANCELLED

    HOLD_DISCREPANCY --> SLOTTED
    HOLD_DISCREPANCY --> RETURN_INITIATED
    HOLD_DISCREPANCY --> CANCELLED

    SLOTTED --> CUSTOMS_CLEARED
    SLOTTED --> HOLD_CUSTOMS
    SLOTTED --> CANCELLED

    HOLD_CUSTOMS --> CUSTOMS_CLEARED
    HOLD_CUSTOMS --> RETURN_INITIATED
    HOLD_CUSTOMS --> CANCELLED

    CUSTOMS_CLEARED --> LINEHAUL_IN_TRANSIT
    CUSTOMS_CLEARED --> CANCELLED

    LINEHAUL_IN_TRANSIT --> AT_PUDO
    LINEHAUL_IN_TRANSIT --> RETURN_INITIATED

    AT_PUDO --> DELIVERED
    AT_PUDO --> COD_COLLECTED
    AT_PUDO --> RETURN_INITIATED

    DELIVERED --> COD_COLLECTED
    DELIVERED --> RETURN_INITIATED

    COD_COLLECTED --> RETURN_INITIATED

    RETURN_INITIATED --> RETURN_IN_TRANSIT
    RETURN_IN_TRANSIT --> RETURN_RECEIVED

    RETURN_RECEIVED --> [*]
    CANCELLED --> [*]
```

---

## 4. Bounded CEGIS & Audit Verification Flow (`FEAT-002`)

Every iteration executes under a hard `max_iters` bound (default `3`), logs an immutable record (`trace_id`, `order_id`, `node`, `iteration`, `verdict`, `unsat_core_json`, `payload_hash`, `created_at_utc`) into `DuckDB`, and fails closed (`converged=False`, `status="ESCALATED_MANUAL"`, `proposal=None`) if constraints remain unsatisfied.

```mermaid
sequenceDiagram
    participant Caller as Caller / Future MCP Tool
    participant CEGIS as CEGISOrchestrator
    participant LLM as ProposalClient (Ollama / MockTransport)
    participant Gate as Pydantic v2 + Symbolic Verifier
    participant DB as DuckDBAuditStore (Lock + to_thread)

    Caller->>CEGIS: run(order_id, node, base_prompt)
    loop iteration = 1 .. max_iters
        CEGIS->>LLM: generate(prompt + prior unsat_core, schema, iteration)
        LLM-->>CEGIS: raw JSON candidate
        CEGIS->>Gate: validate schema & verify symbolic invariants
        alt SCHEMA_ERROR or UNSAT
            Gate-->>CEGIS: verdict + minimal unsat_core
            CEGIS->>DB: append_async(AuditRecord)
            Note over CEGIS: Inject unsat_core into next repair prompt
        else SAT
            Gate-->>CEGIS: verified immutable proposal
            CEGIS->>DB: append_async(AuditRecord)
            CEGIS-->>Caller: CEGISResult(converged=True, CONVERGED)
        end
    end
    CEGIS-->>Caller: CEGISResult(converged=False, ESCALATED_MANUAL, proposal=None)
```

---

## 5. Risk and Control Matrix

| Risk ID | Threat / Failure Mode | Deterministic Control | Verification Oracle |
| :--- | :--- | :--- | :--- |
| **RSK-001** | Malformed or hallucinated LLM JSON payload | Strict `Pydantic v2` boundary schema (`frozen=True`, `extra="forbid"`, `allow_inf_nan=False`, ISO registries) | Schema validation & adversarial fuzz tests |
| **RSK-002** | Domain invariant or business rule violation | Symbolic verifier (`FSM` / `Z3` SMT gate) emitting non-empty `unsat_core()` diagnostics on `UNSAT` | `Hypothesis` property-based solver tests |
| **RSK-003** | Unbounded CEGIS repair loop or silent state corruption | Hard `max_iters` fail-closed guard (`ESCALATED_MANUAL`) & append-only `DuckDB` audit log | `httpx.MockTransport` convergence & persistence tests |
| **RSK-004** | Out-of-order or duplicate partner webhooks corrupting order state | Strict DAG `ALLOWED_TRANSITIONS` table, terminal-state lock, and idempotent `event_id` deduplication | `Hypothesis` stateful FSM testing (>= 500 event sequences) |
| **RSK-005** | Concurrent audit writes dropping rows or overwriting history | `threading.Lock` serialized transactions + `PRIMARY KEY (trace_id, iteration)` monotonic check | Multi-threaded 20-worker parallel `DuckDB` persistence test |
