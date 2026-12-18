"""Z3-backed deterministic slotting path verifier for the FEAT-025 KG."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence

import z3

from logistics_ops.kag_contracts import (
    FAIL_CLOSED_CODES,
    GapCode,
    GraphGap,
    KGEdge,
    KGNode,
    PathVerdict,
    VerdictStatus,
)
from logistics_ops.warehouse import BinAssignment, SKUSpec, WarehouseBin

SOLVER_TIMEOUT_MS = 5000
_ZONE_INDEX = {"dry": 0, "chilled": 1, "frozen": 2}


def graph_from_slotting(
    skus: Sequence[SKUSpec],
    bins: Sequence[WarehouseBin],
    assignments: Sequence[BinAssignment],
) -> tuple[tuple[KGNode, ...], tuple[KGEdge, ...]]:
    """Project slotting inputs into sorted KG nodes and STORED_IN edges."""
    nodes = [
        KGNode(node_id=s.sku_id, kind="SKU", label=s.name, temp_zone=s.temp_zone) for s in skus
    ] + [KGNode(node_id=b.bin_id, kind="BIN", label=b.bin_id, temp_zone=b.temp_zone) for b in bins]
    edges = {(a.sku_id, a.bin_id) for a in assignments if a.sku_id != a.bin_id}
    uniq = {n.node_id: n for n in nodes}
    return (
        tuple(sorted(uniq.values(), key=lambda n: n.node_id)),
        tuple(KGEdge(src_id=s, dst_id=d) for s, d in sorted(edges)),
    )


def _graph_hash(nodes: Iterable[KGNode], edges: Iterable[KGEdge]) -> str:
    doc = {
        "nodes": sorted((n.node_id, n.kind, n.label, n.status, n.temp_zone.value) for n in nodes),
        "edges": sorted((e.src_id, e.dst_id, e.kind) for e in edges),
    }
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _verdict(
    gaps: Iterable[GraphGap],
    core: Iterable[str],
    scope: tuple[str, ...],
    digest: str,
) -> PathVerdict:
    uniq = sorted(
        {(g.code, g.node_id, g.detail): g for g in gaps}.items(),
        key=lambda kv: kv[0],
    )
    gap_t = tuple(g for _, g in uniq)
    core_t = tuple(sorted(set(core)))
    status: VerdictStatus
    if any(g.code in FAIL_CLOSED_CODES for g in gap_t):
        status = "FAIL_CLOSED"
    elif gap_t or core_t:
        status = "REJECTED"
    else:
        status = "PROVEN"
    return PathVerdict(
        status=status,
        scope=scope,
        gaps=gap_t,
        unsat_core=core_t,
        graph_sha256=digest,
    )


def _check_tracked(label: str, constraint: z3.BoolRef) -> tuple[str, list[str]]:
    """Check one tracked constraint; return (sat|unsat|unknown, core labels)."""
    solver = z3.Solver()
    solver.set("timeout", SOLVER_TIMEOUT_MS)
    solver.assert_and_track(constraint, z3.Bool(label))
    res = solver.check()
    if res == z3.sat:
        return "sat", []
    if res == z3.unsat:
        return "unsat", sorted(str(c) for c in solver.unsat_core())
    return "unknown", []


def verify_slotting_paths(
    nodes: Sequence[KGNode],
    edges: Sequence[KGEdge],
    scope: Iterable[str],
) -> PathVerdict:
    """Verify I4 (SKU assigned) and I5 (zone compatibility) over a KG scope."""
    scope_t = tuple(sorted(set(scope)))
    digest = _graph_hash(nodes, edges)
    # S0: empty scope fails closed.
    if not scope_t:
        gap = GraphGap(code="KG_EMPTY_SCOPE", detail="scope is empty")
        return _verdict([gap], [], scope_t, digest)
    by_id = {n.node_id: n for n in nodes}
    # S1: scoped nodes must exist and be VALID.
    unknown = [
        GraphGap(code="KG_UNKNOWN_NODE", node_id=i, detail="not found or revoked")
        for i in scope_t
        if i not in by_id or by_id[i].status != "VALID"
    ]
    if unknown:
        return _verdict(unknown, [], scope_t, digest)
    gaps: list[GraphGap] = []
    good_edges: list[KGEdge] = []
    for e in sorted(edges, key=lambda x: (x.src_id, x.dst_id, x.kind)):
        src, dst = by_id.get(e.src_id), by_id.get(e.dst_id)
        # S2a: edge endpoints must exist and be VALID.
        missing = [
            i for i, n in ((e.src_id, src), (e.dst_id, dst)) if n is None or n.status != "VALID"
        ]
        if missing:
            for i in missing:
                gaps.append(
                    GraphGap(
                        code="KG_DANGLING_EDGE",
                        node_id=i,
                        detail=f"{e.src_id}->{e.dst_id}",
                    )
                )
            continue
        assert src is not None and dst is not None
        # S2b: STORED_IN must be SKU -> BIN.
        if src.kind != "SKU" or dst.kind != "BIN":
            gaps.append(
                GraphGap(
                    code="KG_EDGE_TYPE_VIOLATION",
                    node_id=e.src_id,
                    detail=f"{e.src_id}->{e.dst_id}",
                )
            )
            continue
        good_edges.append(e)
    core: list[str] = []
    zone = {k: z3.IntVal(v) for k, v in _ZONE_INDEX.items()}

    def run(code: GapCode, node_id: str, constraint: z3.BoolRef) -> None:
        label = f"{code}:{node_id}"
        state, found = _check_tracked(label, constraint)
        if state == "unknown":
            gaps.append(GraphGap(code="KG_SOLVER_UNKNOWN", node_id=node_id, detail=label))
        elif state == "unsat":
            core.extend(found)
            gaps.append(GraphGap(code=code, node_id=node_id, detail=label))

    for sid in scope_t:
        node = by_id[sid]
        if node.kind != "SKU":
            continue
        mine = [e for e in good_edges if e.src_id == sid]
        # I4: at least one STORED_IN edge.
        count = z3.IntVal(len(mine))
        run("KG_SKU_UNASSIGNED", sid, count >= 1)
        # I5: every STORED_IN bin shares the SKU temp zone.
        sku_zone = zone[node.temp_zone.value]
        eqs = [sku_zone == zone[by_id[e.dst_id].temp_zone.value] for e in mine]
        if eqs:
            run("KG_SKU_ZONE_INCOMPATIBLE", sid, z3.And(*eqs))
    return _verdict(gaps, core, scope_t, digest)
