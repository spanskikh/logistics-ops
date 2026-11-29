"""Bounded CEGIS verification orchestrator and Ollama/httpx client."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import uuid4

import httpx
from pydantic import BaseModel, Field, ValidationError, model_validator

from logistics_ops.models import (
    AuditRecord,
    CEGISStatus,
    PipelineNode,
    StrictDomainModel,
    StrictFloat,
    StrictInt,
    VerificationVerdict,
    compute_payload_hash,
)
from logistics_ops.store import DuckDBAuditStore

_SHA256_PATTERN = r"^[0-9a-f]{64}$"


def _utc_now() -> datetime:
    """Return the current UTC timezone-aware timestamp."""
    return datetime.now(UTC)


class ProposalClientError(Exception):
    """Raised when an LLM proposal client fails or returns invalid output."""


class SymbolicCheckResult(StrictDomainModel):
    """Deterministic SAT/UNSAT verdict from a symbolic verification gate."""

    verdict: VerificationVerdict
    unsat_core: tuple[str, ...] = ()
    diagnostics: str = ""

    @model_validator(mode="after")
    def _check_verdict_consistency(self) -> SymbolicCheckResult:
        if self.verdict == VerificationVerdict.SCHEMA_ERROR:
            raise ValueError("SymbolicCheckResult only allows SAT or UNSAT verdicts.")
        if self.verdict == VerificationVerdict.SAT and self.unsat_core:
            raise ValueError("SAT verdict must not contain unsat_core entries.")
        if self.verdict == VerificationVerdict.UNSAT and not self.unsat_core:
            raise ValueError("UNSAT verdict requires at least one unsat_core reason.")
        return self

    @classmethod
    def sat(cls, diagnostics: str = "") -> SymbolicCheckResult:
        """Build a passing SAT symbolic verdict."""
        return cls(
            verdict=VerificationVerdict.SAT,
            unsat_core=(),
            diagnostics=diagnostics,
        )

    @classmethod
    def unsat(
        cls,
        unsat_core: Sequence[str],
        diagnostics: str = "",
    ) -> SymbolicCheckResult:
        """Build a failing UNSAT symbolic verdict with counterexample labels."""
        return cls(
            verdict=VerificationVerdict.UNSAT,
            unsat_core=tuple(unsat_core),
            diagnostics=diagnostics,
        )


class CEGISIterationTrace(StrictDomainModel):
    """Immutable trace record for a single CEGIS synthesis iteration."""

    iteration: StrictInt = Field(ge=1)
    verdict: VerificationVerdict
    unsat_core: tuple[str, ...] = ()
    payload_hash: str = Field(pattern=_SHA256_PATTERN)
    raw_response: str
    diagnostics: str = ""


def _default_ollama_base_url() -> str:
    """Resolve Ollama base URL from OLLAMA_URL with localhost fallback."""
    return os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")


class CEGISConfig(StrictDomainModel):
    """Configuration bounds for the CEGIS synthesis and repair loop."""

    max_iters: StrictInt = Field(default=3, ge=1, le=20)
    model_name: str = Field(default="qwen2.5:7b-instruct", min_length=1, max_length=128)
    ollama_base_url: str = Field(
        default_factory=_default_ollama_base_url,
        min_length=1,
        max_length=256,
    )
    timeout_seconds: StrictFloat = Field(default=30.0, gt=0.0, le=300.0)
    temperature: StrictFloat = Field(default=0.0, ge=0.0, le=2.0)


class CEGISResult[TProposal: BaseModel](StrictDomainModel):
    """Immutable final outcome of a bounded CEGIS verification run."""

    trace_id: str = Field(min_length=1, max_length=128)
    order_id: str = Field(min_length=1, max_length=64)
    node: PipelineNode
    converged: bool
    status: CEGISStatus
    iterations_used: StrictInt = Field(ge=1)
    max_iters: StrictInt = Field(ge=1)
    proposal: TProposal | None = None
    last_unsat_core: tuple[str, ...] = ()
    traces: tuple[CEGISIterationTrace, ...] = ()

    @model_validator(mode="after")
    def _check_fail_closed_invariants(self) -> CEGISResult[TProposal]:
        if self.iterations_used > self.max_iters:
            raise ValueError("iterations_used cannot exceed max_iters.")
        if len(self.traces) != self.iterations_used:
            raise ValueError("traces length must match iterations_used.")
        if self.converged:
            if self.status != CEGISStatus.CONVERGED:
                raise ValueError("Converged result must have status CONVERGED.")
            if self.proposal is None:
                raise ValueError("Converged result must include a verified proposal.")
            if self.last_unsat_core:
                raise ValueError("Converged result must have empty last_unsat_core.")
        else:
            if self.status != CEGISStatus.ESCALATED_MANUAL:
                raise ValueError("Non-converged result must escalate manually.")
            if self.proposal is not None:
                raise ValueError("Fail-closed result must not expose a proposal.")
            if not self.last_unsat_core:
                raise ValueError("Fail-closed result must include last_unsat_core.")
        return self


class ProposalClient(Protocol):
    """Protocol for async structured proposal generation backends."""

    async def generate(
        self,
        *,
        prompt: str,
        schema: dict[str, Any],
        iteration: int,
    ) -> str:
        """Return a raw JSON string candidate matching the target schema."""
        ...


class OllamaProposalClient:
    """Async httpx client targeting local Ollama or httpx.MockTransport."""

    def __init__(
        self,
        config: CEGISConfig | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._config = config if config is not None else CEGISConfig()
        self._transport = transport
        self._injected_client = client

    async def generate(
        self,
        *,
        prompt: str,
        schema: dict[str, Any],
        iteration: int,
    ) -> str:
        """Invoke /api/generate and return the raw candidate JSON string."""
        del iteration
        body: dict[str, Any] = {
            "model": self._config.model_name,
            "prompt": prompt,
            "format": schema,
            "stream": False,
            "options": {"temperature": self._config.temperature},
        }
        try:
            if self._injected_client is not None:
                response = await self._injected_client.post(
                    f"{self._config.ollama_base_url.rstrip('/')}/api/generate",
                    json=body,
                    timeout=self._config.timeout_seconds,
                )
            else:
                async with httpx.AsyncClient(
                    base_url=self._config.ollama_base_url.rstrip("/"),
                    timeout=self._config.timeout_seconds,
                    transport=self._transport,
                ) as temp_client:
                    response = await temp_client.post("/api/generate", json=body)
            response.raise_for_status()
            envelope = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProposalClientError(f"Ollama transport error: {exc}") from exc

        if not isinstance(envelope, dict) or "response" not in envelope:
            raise ProposalClientError("Ollama payload missing 'response' field.")
        raw = envelope["response"]
        if isinstance(raw, str):
            return raw
        if isinstance(raw, dict):
            return json.dumps(raw, sort_keys=True, separators=(",", ":"))
        raise ProposalClientError("Ollama 'response' field must be str or dict.")


def build_repair_prompt(
    base_prompt: str,
    feedback: Sequence[str],
    iteration: int,
) -> str:
    """Deterministically build initial or counterexample-guided repair prompt."""
    if iteration <= 1 or not feedback:
        return base_prompt
    lines = [
        base_prompt,
        "",
        f"Repair attempt {iteration}: previous proposal failed verification.",
        "Fix every violated constraint listed below and return valid JSON only:",
    ]
    for reason in feedback:
        lines.append(f"- {reason}")
    return "\n".join(lines)


def _extract_schema_errors(exc: ValidationError) -> tuple[str, ...]:
    """Extract sorted deterministic error codes from a ValidationError."""
    codes: set[str] = set()
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ())) or "root"
        err_type = str(err.get("type", "validation_error"))
        codes.add(f"SCHEMA_ERROR:{loc}:{err_type}")
    if not codes:
        return ("SCHEMA_ERROR:root:unknown",)
    return tuple(sorted(codes))


class CEGISOrchestrator[TProposal: BaseModel]:
    """Bounded neuro-symbolic synthesis loop with fail-closed audit logging."""

    def __init__(
        self,
        *,
        proposal_model: type[TProposal],
        verifier: Callable[[TProposal], SymbolicCheckResult],
        client: ProposalClient,
        audit_store: DuckDBAuditStore | None = None,
        config: CEGISConfig | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._proposal_model = proposal_model
        self._verifier = verifier
        self._client = client
        self._audit_store = audit_store
        self._config = config if config is not None else CEGISConfig()
        self._clock = clock

    async def _persist_audit(
        self,
        *,
        trace_id: str,
        order_id: str,
        node: PipelineNode,
        iteration: int,
        verdict: VerificationVerdict,
        unsat_core: Sequence[str],
        payload_hash: str,
    ) -> None:
        if self._audit_store is None:
            return
        record = AuditRecord(
            trace_id=trace_id,
            order_id=order_id,
            node=node,
            iteration=iteration,
            verdict=verdict,
            unsat_core_json=json.dumps(list(unsat_core), separators=(",", ":")),
            payload_hash=payload_hash,
            created_at_utc=self._clock(),
        )
        await self._audit_store.append_async(record)

    async def run(
        self,
        *,
        order_id: str,
        node: PipelineNode,
        base_prompt: str,
        trace_id: str | None = None,
    ) -> CEGISResult[TProposal]:
        """Execute up to max_iters synthesis/verify rounds, failing closed."""
        run_trace_id = trace_id if trace_id is not None else uuid4().hex
        schema = self._proposal_model.model_json_schema()
        traces: list[CEGISIterationTrace] = []
        prior_feedback: tuple[str, ...] = ()

        for iteration in range(1, self._config.max_iters + 1):
            prompt = build_repair_prompt(base_prompt, prior_feedback, iteration)
            try:
                raw_response = await self._client.generate(
                    prompt=prompt,
                    schema=schema,
                    iteration=iteration,
                )
            except ProposalClientError as exc:
                prior_feedback = ("LLM_TRANSPORT_ERROR",)
                payload_hash = compute_payload_hash(f"transport_error:{exc}")
                await self._persist_audit(
                    trace_id=run_trace_id,
                    order_id=order_id,
                    node=node,
                    iteration=iteration,
                    verdict=VerificationVerdict.SCHEMA_ERROR,
                    unsat_core=prior_feedback,
                    payload_hash=payload_hash,
                )
                traces.append(
                    CEGISIterationTrace(
                        iteration=iteration,
                        verdict=VerificationVerdict.SCHEMA_ERROR,
                        unsat_core=prior_feedback,
                        payload_hash=payload_hash,
                        raw_response="",
                        diagnostics=str(exc),
                    )
                )
                continue

            try:
                proposal = self._proposal_model.model_validate_json(raw_response)
            except ValidationError as exc:
                prior_feedback = _extract_schema_errors(exc)
                payload_hash = compute_payload_hash(raw_response)
                await self._persist_audit(
                    trace_id=run_trace_id,
                    order_id=order_id,
                    node=node,
                    iteration=iteration,
                    verdict=VerificationVerdict.SCHEMA_ERROR,
                    unsat_core=prior_feedback,
                    payload_hash=payload_hash,
                )
                traces.append(
                    CEGISIterationTrace(
                        iteration=iteration,
                        verdict=VerificationVerdict.SCHEMA_ERROR,
                        unsat_core=prior_feedback,
                        payload_hash=payload_hash,
                        raw_response=raw_response,
                        diagnostics="Pydantic schema validation failed.",
                    )
                )
                continue

            payload_hash = compute_payload_hash(proposal)
            check = self._verifier(proposal)
            await self._persist_audit(
                trace_id=run_trace_id,
                order_id=order_id,
                node=node,
                iteration=iteration,
                verdict=check.verdict,
                unsat_core=check.unsat_core,
                payload_hash=payload_hash,
            )
            traces.append(
                CEGISIterationTrace(
                    iteration=iteration,
                    verdict=check.verdict,
                    unsat_core=check.unsat_core,
                    payload_hash=payload_hash,
                    raw_response=raw_response,
                    diagnostics=check.diagnostics,
                )
            )

            if check.verdict == VerificationVerdict.SAT:
                return CEGISResult[TProposal](
                    trace_id=run_trace_id,
                    order_id=order_id,
                    node=node,
                    converged=True,
                    status=CEGISStatus.CONVERGED,
                    iterations_used=iteration,
                    max_iters=self._config.max_iters,
                    proposal=proposal,
                    last_unsat_core=(),
                    traces=tuple(traces),
                )

            prior_feedback = check.unsat_core

        return CEGISResult[TProposal](
            trace_id=run_trace_id,
            order_id=order_id,
            node=node,
            converged=False,
            status=CEGISStatus.ESCALATED_MANUAL,
            iterations_used=self._config.max_iters,
            max_iters=self._config.max_iters,
            proposal=None,
            last_unsat_core=prior_feedback or ("MAX_ITERS_EXCEEDED",),
            traces=tuple(traces),
        )
