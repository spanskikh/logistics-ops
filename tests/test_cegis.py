"""Deterministic httpx.MockTransport tests for bounded CEGIS orchestration."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import Field, ValidationError

from logistics_ops.cegis import (
    CEGISConfig,
    CEGISIterationTrace,
    CEGISOrchestrator,
    CEGISResult,
    OllamaProposalClient,
    ProposalClientError,
    SymbolicCheckResult,
    build_repair_prompt,
)
from logistics_ops.models import (
    CEGISStatus,
    PipelineNode,
    StrictDomainModel,
    StrictFloat,
    VerificationVerdict,
    compute_payload_hash,
)
from logistics_ops.store import DuckDBAuditStore

BASE_UTC = datetime(2026, 10, 1, 8, 0, 0, tzinfo=UTC)


class _SlotProposal(StrictDomainModel):
    """Minimal strict proposal schema for offline CEGIS verification."""

    bin_id: str = Field(min_length=1, max_length=32)
    temp_zone: str = Field(min_length=1, max_length=16)
    assigned_weight_kg: StrictFloat = Field(gt=0.0, le=500.0)


def _deterministic_clock() -> Any:
    tick = 0

    def _next() -> datetime:
        nonlocal tick
        tick += 1
        return BASE_UTC + timedelta(seconds=tick)

    return _next


def _slot_verifier(proposal: _SlotProposal) -> SymbolicCheckResult:
    violations: list[str] = []
    if proposal.temp_zone != "chilled":
        violations.append("TEMP_ZONE_MISMATCH")
    if proposal.assigned_weight_kg > 25.0:
        violations.append("WEIGHT_CAP_EXCEEDED")
    if proposal.bin_id.startswith("CHEM-"):
        violations.append("SEGREGATION_CHEM_FOOD")
    if violations:
        return SymbolicCheckResult.unsat(
            unsat_core=violations,
            diagnostics="Slot invariants failed.",
        )
    return SymbolicCheckResult.sat(diagnostics="All slot invariants satisfied.")


def _make_mock_transport(
    responses: list[httpx.Response],
    captured_bodies: list[dict[str, Any]],
) -> httpx.MockTransport:
    index = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal index
        assert request.method == "POST"
        assert request.url.path == "/api/generate"
        payload = json.loads(request.content.decode("utf-8"))
        assert isinstance(payload, dict)
        captured_bodies.append(payload)
        resp = responses[index]
        index += 1
        return resp

    return httpx.MockTransport(handler)


def _ollama_ok(raw_response: str | dict[str, Any]) -> httpx.Response:
    return httpx.Response(status_code=200, json={"response": raw_response})


async def test_cegis_first_pass_sat_converges_and_persists_audit() -> None:
    captured: list[dict[str, Any]] = []
    good_json = json.dumps(
        {"bin_id": "CHILL-A1", "temp_zone": "chilled", "assigned_weight_kg": 12.5},
        sort_keys=True,
    )
    transport = _make_mock_transport([_ollama_ok(good_json)], captured)
    config = CEGISConfig(max_iters=3, model_name="qwen2.5:7b-instruct", temperature=0.0)
    client = OllamaProposalClient(config=config, transport=transport)

    with DuckDBAuditStore(":memory:") as store:
        orch = CEGISOrchestrator(
            proposal_model=_SlotProposal,
            verifier=_slot_verifier,
            client=client,
            audit_store=store,
            config=config,
            clock=_deterministic_clock(),
        )
        base_prompt = "Assign chilled dairy pallet (12.5 kg) to a safe bin."
        result = await orch.run(
            order_id="ORD-SAT-1",
            node=PipelineNode.INBOUND_WAREHOUSE,
            base_prompt=base_prompt,
            trace_id="trace-sat-1",
        )

        assert result.converged is True
        assert result.status == CEGISStatus.CONVERGED
        assert result.iterations_used == 1
        assert result.max_iters == 3
        assert result.last_unsat_core == ()
        assert result.proposal == _SlotProposal(
            bin_id="CHILL-A1",
            temp_zone="chilled",
            assigned_weight_kg=12.5,
        )
        assert len(result.traces) == 1
        assert result.traces[0].iteration == 1
        assert result.traces[0].verdict == VerificationVerdict.SAT

        # Verify request payload sent to Ollama /api/generate
        assert len(captured) == 1
        assert captured[0]["model"] == "qwen2.5:7b-instruct"
        assert captured[0]["prompt"] == base_prompt
        assert captured[0]["stream"] is False
        assert captured[0]["options"] == {"temperature": 0.0}
        assert captured[0]["format"] == _SlotProposal.model_json_schema()

        # Verify DuckDB audit persistence
        rows = store.get_trace("trace-sat-1")
        assert len(rows) == 1
        assert rows[0].order_id == "ORD-SAT-1"
        assert rows[0].node == PipelineNode.INBOUND_WAREHOUSE
        assert rows[0].iteration == 1
        assert rows[0].verdict == VerificationVerdict.SAT
        assert rows[0].unsat_core_json == "[]"
        assert rows[0].payload_hash == compute_payload_hash(result.proposal)
        assert rows[0].created_at_utc == BASE_UTC + timedelta(seconds=1)


async def test_cegis_unsat_to_sat_injects_unsat_core_into_repair_prompt() -> None:
    captured: list[dict[str, Any]] = []
    bad_json = json.dumps(
        {"bin_id": "CHEM-09", "temp_zone": "dry", "assigned_weight_kg": 40.0}
    )
    repaired_json = json.dumps(
        {"bin_id": "CHILL-B2", "temp_zone": "chilled", "assigned_weight_kg": 20.0}
    )
    transport = _make_mock_transport(
        [_ollama_ok(bad_json), _ollama_ok(repaired_json)],
        captured,
    )
    config = CEGISConfig(max_iters=3)
    client = OllamaProposalClient(config=config, transport=transport)

    with DuckDBAuditStore(":memory:") as store:
        orch = CEGISOrchestrator(
            proposal_model=_SlotProposal,
            verifier=_slot_verifier,
            client=client,
            audit_store=store,
            config=config,
            clock=_deterministic_clock(),
        )
        base_prompt = "Slot chilled food item within 25 kg limit."
        result = await orch.run(
            order_id="ORD-REPAIR-1",
            node=PipelineNode.INBOUND_WAREHOUSE,
            base_prompt=base_prompt,
            trace_id="trace-repair-1",
        )

        assert result.converged is True
        assert result.status == CEGISStatus.CONVERGED
        assert result.iterations_used == 2
        assert result.proposal == _SlotProposal(
            bin_id="CHILL-B2",
            temp_zone="chilled",
            assigned_weight_kg=20.0,
        )
        assert result.last_unsat_core == ()
        assert [t.verdict for t in result.traces] == [
            VerificationVerdict.UNSAT,
            VerificationVerdict.SAT,
        ]

        # Iteration 1 uses base prompt; iteration 2 injects all unsat_core labels
        assert len(captured) == 2
        assert captured[0]["prompt"] == base_prompt
        repair_prompt = captured[1]["prompt"]
        assert "Repair attempt 2:" in repair_prompt
        assert "- TEMP_ZONE_MISMATCH" in repair_prompt
        assert "- WEIGHT_CAP_EXCEEDED" in repair_prompt
        assert "- SEGREGATION_CHEM_FOOD" in repair_prompt

        rows = store.get_trace("trace-repair-1")
        assert len(rows) == 2
        assert rows[0].iteration == 1
        assert rows[0].verdict == VerificationVerdict.UNSAT
        assert json.loads(rows[0].unsat_core_json) == [
            "TEMP_ZONE_MISMATCH",
            "WEIGHT_CAP_EXCEEDED",
            "SEGREGATION_CHEM_FOOD",
        ]
        assert rows[1].iteration == 2
        assert rows[1].verdict == VerificationVerdict.SAT
        assert rows[1].unsat_core_json == "[]"


async def test_cegis_recovers_from_malformed_json_and_schema_error() -> None:
    captured: list[dict[str, Any]] = []
    malformed_raw = "{not valid json"
    extra_key_raw = json.dumps(
        {
            "bin_id": "CHILL-C1",
            "temp_zone": "chilled",
            "assigned_weight_kg": 10.0,
            "hallucinated_field": "nope",
        }
    )
    valid_raw = json.dumps(
        {"bin_id": "CHILL-C1", "temp_zone": "chilled", "assigned_weight_kg": 10.0}
    )
    transport = _make_mock_transport(
        [
            _ollama_ok(malformed_raw),
            _ollama_ok(extra_key_raw),
            _ollama_ok(valid_raw),
        ],
        captured,
    )
    config = CEGISConfig(max_iters=3)
    client = OllamaProposalClient(config=config, transport=transport)

    with DuckDBAuditStore(":memory:") as store:
        orch = CEGISOrchestrator(
            proposal_model=_SlotProposal,
            verifier=_slot_verifier,
            client=client,
            audit_store=store,
            config=config,
            clock=_deterministic_clock(),
        )
        result = await orch.run(
            order_id="ORD-SCHEMA-1",
            node=PipelineNode.CEGIS_GENERIC,
            base_prompt="Emit a valid _SlotProposal JSON object.",
            trace_id="trace-schema-1",
        )

        assert result.converged is True
        assert result.status == CEGISStatus.CONVERGED
        assert result.iterations_used == 3
        assert result.proposal is not None
        assert result.proposal.bin_id == "CHILL-C1"
        assert [t.verdict for t in result.traces] == [
            VerificationVerdict.SCHEMA_ERROR,
            VerificationVerdict.SCHEMA_ERROR,
            VerificationVerdict.SAT,
        ]

        # Confirm schema error codes were injected into subsequent repair prompts
        assert "SCHEMA_ERROR:" in captured[1]["prompt"]
        assert "json_invalid" in captured[1]["prompt"]
        assert "SCHEMA_ERROR:hallucinated_field:extra_forbidden" in captured[2]["prompt"]

        rows = store.get_trace("trace-schema-1")
        assert len(rows) == 3
        assert [r.iteration for r in rows] == [1, 2, 3]
        assert [r.verdict for r in rows] == [
            VerificationVerdict.SCHEMA_ERROR,
            VerificationVerdict.SCHEMA_ERROR,
            VerificationVerdict.SAT,
        ]
        assert rows[0].payload_hash == compute_payload_hash(malformed_raw)
        assert rows[1].payload_hash == compute_payload_hash(extra_key_raw)


async def test_cegis_fail_closed_exhaustion_persists_three_unsat_rows() -> None:
    captured: list[dict[str, Any]] = []
    unsat_1 = json.dumps(
        {"bin_id": "DRY-1", "temp_zone": "dry", "assigned_weight_kg": 10.0}
    )
    unsat_2 = json.dumps(
        {"bin_id": "CHILL-1", "temp_zone": "chilled", "assigned_weight_kg": 55.0}
    )
    unsat_3 = json.dumps(
        {"bin_id": "CHEM-3", "temp_zone": "chilled", "assigned_weight_kg": 15.0}
    )
    transport = _make_mock_transport(
        [_ollama_ok(unsat_1), _ollama_ok(unsat_2), _ollama_ok(unsat_3)],
        captured,
    )
    config = CEGISConfig(max_iters=3)
    client = OllamaProposalClient(config=config, transport=transport)

    with DuckDBAuditStore(":memory:") as store:
        orch = CEGISOrchestrator(
            proposal_model=_SlotProposal,
            verifier=_slot_verifier,
            client=client,
            audit_store=store,
            config=config,
            clock=_deterministic_clock(),
        )
        result = await orch.run(
            order_id="ORD-FAIL-1",
            node=PipelineNode.INBOUND_WAREHOUSE,
            base_prompt="Attempt impossible slotting.",
            trace_id="trace-fail-1",
        )

        assert result.converged is False
        assert result.status == CEGISStatus.ESCALATED_MANUAL
        assert result.proposal is None
        assert result.iterations_used == 3
        assert result.max_iters == 3
        assert result.last_unsat_core == ("SEGREGATION_CHEM_FOOD",)
        assert len(result.traces) == 3
        assert all(t.verdict == VerificationVerdict.UNSAT for t in result.traces)

        # Prompt progression reflects exact prior iteration counterexample
        assert "- TEMP_ZONE_MISMATCH" in captured[1]["prompt"]
        assert "- WEIGHT_CAP_EXCEEDED" in captured[2]["prompt"]

        rows = store.get_trace("trace-fail-1")
        assert len(rows) == 3
        assert [r.iteration for r in rows] == [1, 2, 3]
        assert [r.verdict for r in rows] == [
            VerificationVerdict.UNSAT,
            VerificationVerdict.UNSAT,
            VerificationVerdict.UNSAT,
        ]
        assert [json.loads(r.unsat_core_json) for r in rows] == [
            ["TEMP_ZONE_MISMATCH"],
            ["WEIGHT_CAP_EXCEEDED"],
            ["SEGREGATION_CHEM_FOOD"],
        ]


async def test_cegis_recovers_from_http_transport_error_with_injected_client() -> None:
    captured: list[dict[str, Any]] = []
    dict_payload = {
        "bin_id": "CHILL-D1",
        "temp_zone": "chilled",
        "assigned_weight_kg": 8.0,
    }
    transport = _make_mock_transport(
        [
            httpx.Response(status_code=503, text="service unavailable"),
            _ollama_ok(dict_payload),
        ],
        captured,
    )
    config = CEGISConfig(max_iters=2)

    async with httpx.AsyncClient(transport=transport) as injected:
        client = OllamaProposalClient(config=config, client=injected)
        with DuckDBAuditStore(":memory:") as store:
            orch = CEGISOrchestrator(
                proposal_model=_SlotProposal,
                verifier=_slot_verifier,
                client=client,
                audit_store=store,
                config=config,
                clock=_deterministic_clock(),
            )
            result = await orch.run(
                order_id="ORD-HTTP-1",
                node=PipelineNode.CEGIS_GENERIC,
                base_prompt="Retry after transient 503.",
                trace_id="trace-http-1",
            )

            assert result.converged is True
            assert result.iterations_used == 2
            assert result.traces[0].verdict == VerificationVerdict.SCHEMA_ERROR
            assert result.traces[0].unsat_core == ("LLM_TRANSPORT_ERROR",)
            assert result.traces[1].verdict == VerificationVerdict.SAT
            assert "- LLM_TRANSPORT_ERROR" in captured[1]["prompt"]
            assert store.count() == 2


@pytest.mark.parametrize(
    "bad_response",
    [
        httpx.Response(status_code=200, text="not-json"),
        httpx.Response(status_code=200, json={"no_response_key": True}),
        httpx.Response(status_code=200, json={"response": ["invalid", "list"]}),
        httpx.Response(status_code=500, json={"error": "boom"}),
    ],
)
async def test_ollama_proposal_client_raises_on_invalid_envelopes(
    bad_response: httpx.Response,
) -> None:
    transport = httpx.MockTransport(lambda _req: bad_response)
    client = OllamaProposalClient(transport=transport)
    with pytest.raises(ProposalClientError):
        await client.generate(
            prompt="hello",
            schema=_SlotProposal.model_json_schema(),
            iteration=1,
        )


def test_symbolic_check_and_cegis_result_invariants() -> None:
    with pytest.raises(ValidationError):
        SymbolicCheckResult(
            verdict=VerificationVerdict.SCHEMA_ERROR,
            unsat_core=("BAD",),
        )
    with pytest.raises(ValidationError):
        SymbolicCheckResult(
            verdict=VerificationVerdict.SAT,
            unsat_core=("UNEXPECTED",),
        )
    with pytest.raises(ValidationError):
        SymbolicCheckResult(
            verdict=VerificationVerdict.UNSAT,
            unsat_core=(),
        )

    trace_sat = CEGISIterationTrace(
        iteration=1,
        verdict=VerificationVerdict.SAT,
        unsat_core=(),
        payload_hash="a" * 64,
        raw_response="{}",
    )
    prop = _SlotProposal(
        bin_id="CHILL-1",
        temp_zone="chilled",
        assigned_weight_kg=5.0,
    )

    # Fail-closed result cannot expose a proposal
    with pytest.raises(ValidationError):
        CEGISResult[_SlotProposal](
            trace_id="t1",
            order_id="ORD-1",
            node=PipelineNode.CEGIS_GENERIC,
            converged=False,
            status=CEGISStatus.ESCALATED_MANUAL,
            iterations_used=1,
            max_iters=3,
            proposal=prop,
            last_unsat_core=("FAIL",),
            traces=(trace_sat,),
        )

    # Converged result must have a proposal and empty unsat_core
    with pytest.raises(ValidationError):
        CEGISResult[_SlotProposal](
            trace_id="t2",
            order_id="ORD-1",
            node=PipelineNode.CEGIS_GENERIC,
            converged=True,
            status=CEGISStatus.CONVERGED,
            iterations_used=1,
            max_iters=3,
            proposal=None,
            last_unsat_core=(),
            traces=(trace_sat,),
        )


def test_build_repair_prompt_is_deterministic() -> None:
    base = "Select bin."
    assert build_repair_prompt(base, ("RULE_1",), iteration=1) == base
    assert build_repair_prompt(base, (), iteration=2) == base
    repaired = build_repair_prompt(base, ("RULE_1", "RULE_2"), iteration=2)
    assert repaired.startswith(base)
    assert "Repair attempt 2:" in repaired
    assert "- RULE_1" in repaired
    assert "- RULE_2" in repaired


def test_cegis_config_reads_ollama_url_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OLLAMA_URL", raising=False)
    assert CEGISConfig().ollama_base_url == "http://127.0.0.1:11434"

    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:21434")
    assert CEGISConfig().ollama_base_url == "http://127.0.0.1:21434"

    explicit = CEGISConfig(ollama_base_url="http://127.0.0.1:31434")
    assert explicit.ollama_base_url == "http://127.0.0.1:31434"


async def test_ollama_proposal_client_uses_env_ollama_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:21434")
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return _ollama_ok(
            {"bin_id": "A1", "temp_zone": "dry", "assigned_weight_kg": 1.0}
        )

    client = OllamaProposalClient(transport=httpx.MockTransport(handler))
    raw = await client.generate(
        prompt="test",
        schema=_SlotProposal.model_json_schema(),
        iteration=1,
    )
    assert '"bin_id":"A1"' in raw
    assert seen_urls == ["http://127.0.0.1:21434/api/generate"]
