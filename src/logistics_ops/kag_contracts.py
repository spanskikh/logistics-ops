"""Strict Pydantic contracts for the FEAT-025 slotting knowledge graph."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from logistics_ops.models import TempZone

NodeKind = Literal["SKU", "BIN"]
EdgeKind = Literal["STORED_IN"]
NodeStatus = Literal["VALID", "REVOKED"]
GapCode = Literal[
    "KG_EMPTY_SCOPE",
    "KG_UNKNOWN_NODE",
    "KG_DANGLING_EDGE",
    "KG_EDGE_TYPE_VIOLATION",
    "KG_SKU_UNASSIGNED",
    "KG_SKU_ZONE_INCOMPATIBLE",
    "KG_SOLVER_UNKNOWN",
]
VerdictStatus = Literal["PROVEN", "REJECTED", "FAIL_CLOSED"]

FAIL_CLOSED_CODES: frozenset[str] = frozenset(
    {"KG_EMPTY_SCOPE", "KG_UNKNOWN_NODE", "KG_SOLVER_UNKNOWN"}
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class _KGModel(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class KGNode(_KGModel):
    """Knowledge-graph node (SKU or BIN) carrying its thermal zone."""

    node_id: str = Field(min_length=1, max_length=64)
    kind: NodeKind
    label: str = Field(min_length=1, max_length=160)
    status: NodeStatus = "VALID"
    temp_zone: TempZone


class KGEdge(_KGModel):
    """Directed knowledge-graph edge."""

    src_id: str = Field(min_length=1, max_length=64)
    dst_id: str = Field(min_length=1, max_length=64)
    kind: EdgeKind = "STORED_IN"

    @model_validator(mode="after")
    def _no_self_loop(self) -> KGEdge:
        if self.src_id == self.dst_id:
            raise ValueError("src_id must differ from dst_id.")
        return self


class GraphGap(_KGModel):
    """Single deterministic verification gap."""

    code: GapCode
    node_id: str = Field(default="", max_length=64)
    detail: str = Field(default="", max_length=256)


class PathVerdict(_KGModel):
    """Deterministic verdict of a slotting path verification (no timings)."""

    status: VerdictStatus
    scope: tuple[str, ...] = ()
    gaps: tuple[GraphGap, ...] = ()
    unsat_core: tuple[str, ...] = ()
    graph_sha256: str

    @model_validator(mode="after")
    def _check_invariants(self) -> PathVerdict:
        if not _SHA256_RE.match(self.graph_sha256):
            raise ValueError("graph_sha256 must be 64 lowercase hex chars.")
        if self.scope != tuple(sorted(set(self.scope))):
            raise ValueError("scope must be sorted and unique.")
        keys = [(g.code, g.node_id, g.detail) for g in self.gaps]
        if keys != sorted(keys):
            raise ValueError("gaps must be sorted.")
        if self.unsat_core != tuple(sorted(self.unsat_core)):
            raise ValueError("unsat_core must be sorted.")
        proven = self.status == "PROVEN"
        if proven != (not self.gaps and not self.unsat_core):
            raise ValueError("PROVEN iff gaps and unsat_core are empty.")
        has_fc = any(g.code in FAIL_CLOSED_CODES for g in self.gaps)
        if has_fc != (self.status == "FAIL_CLOSED"):
            raise ValueError("FAIL_CLOSED iff a fail-closed gap code is present.")
        return self
