"""FEAT-025 Slice 2: slotting knowledge-graph contracts, store and verifier."""

from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from logistics_ops.kag_contracts import GraphGap, KGEdge, KGNode, PathVerdict
from logistics_ops.kag_store import KnowledgeGraphError, KnowledgeGraphStore
from logistics_ops.kag_verifier import graph_from_slotting, verify_slotting_paths
from logistics_ops.models import TempZone
from logistics_ops.store import AuditStoreError
from logistics_ops.warehouse import BinAssignment, SKUSpec, WarehouseBin

ZONES = list(TempZone)


def _sku(sid: str, zone: TempZone = TempZone.DRY) -> SKUSpec:
    return SKUSpec(
        sku_id=sid,
        name=f"name {sid}",
        temp_zone=zone,
        unit_weight_kg=1.0,
        unit_volume_cm3=10.0,
    )


def _bin(bid: str, zone: TempZone = TempZone.DRY) -> WarehouseBin:
    return WarehouseBin(
        bin_id=bid,
        aisle=1,
        bay=1,
        temp_zone=zone,
        max_weight_kg=100.0,
        max_volume_cm3=1000.0,
    )


def _graph(
    skus: list[SKUSpec], bins: list[WarehouseBin], pairs: list[tuple[str, str]]
) -> tuple[tuple[KGNode, ...], tuple[KGEdge, ...]]:
    return graph_from_slotting(skus, bins, [BinAssignment(sku_id=s, bin_id=b) for s, b in pairs])


# L1-L4: contracts / store ---------------------------------------------------


def test_l1_node_edge_strict_contracts() -> None:
    with pytest.raises(ValidationError):
        KGNode(node_id="a", kind="SKU", label="x")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        KGNode(node_id="a", kind="SKU", label="x", temp_zone="dry")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        KGEdge(src_id="a", dst_id="a")
    with pytest.raises(ValidationError):
        KGEdge(src_id="a", dst_id="b", extra=1)  # type: ignore[call-arg]


def test_l2_verdict_invariants() -> None:
    sha = "0" * 64
    assert PathVerdict(status="PROVEN", scope=("a",), graph_sha256=sha)
    with pytest.raises(ValidationError):
        PathVerdict(status="PROVEN", graph_sha256="xyz")
    gap = GraphGap(code="KG_SKU_UNASSIGNED", node_id="a")
    with pytest.raises(ValidationError):
        PathVerdict(status="PROVEN", gaps=(gap,), graph_sha256=sha)
    with pytest.raises(ValidationError):
        PathVerdict(status="REJECTED", unsat_core=("b", "a"), graph_sha256=sha)


def test_l3_store_roundtrip_and_delete(tmp_path: Path) -> None:
    nodes, edges = _graph([_sku("S1")], [_bin("B1")], [("S1", "B1")])
    with KnowledgeGraphStore(tmp_path / "kg.duckdb") as store:
        for n in nodes:
            store.upsert_node(n)
        for e in edges:
            store.upsert_edge(e)
            store.upsert_edge(e)
        assert store.load_graph() == (nodes, edges)
        verdict = verify_slotting_paths(nodes, edges, ["S1"])
        store.record_verdict(verdict)
        store.record_verdict(verdict)
        assert store.load_verdicts() == (verdict,)
        assert store.delete_node("B1") is True
        assert store.delete_node("B1") is False
        loaded_nodes, loaded_edges = store.load_graph()
        assert [n.node_id for n in loaded_nodes] == ["S1"]
        assert loaded_edges == ()


def test_l4_store_closed_raises() -> None:
    store = KnowledgeGraphStore()
    store.close()
    store.close()
    assert issubclass(KnowledgeGraphError, AuditStoreError)
    with pytest.raises(KnowledgeGraphError):
        store.load_graph()
    with pytest.raises(KnowledgeGraphError):
        with store:
            pass


# K6-K10: verifier -----------------------------------------------------------


def test_k6_proven_valid_slotting() -> None:
    nodes, edges = _graph(
        [_sku("S1"), _sku("S2", TempZone.FROZEN)],
        [_bin("B1"), _bin("B2", TempZone.FROZEN)],
        [("S1", "B1"), ("S2", "B2")],
    )
    v = verify_slotting_paths(nodes, edges, ["S2", "S1"])
    assert v.status == "PROVEN"
    assert v.gaps == () and v.unsat_core == ()
    assert v.scope == ("S1", "S2")
    assert v == verify_slotting_paths(nodes, edges, ["S1", "S2"])


def test_k7_fail_closed_scope_and_unknown() -> None:
    nodes, edges = _graph([_sku("S1")], [_bin("B1")], [("S1", "B1")])
    empty = verify_slotting_paths(nodes, edges, [])
    assert empty.status == "FAIL_CLOSED"
    assert empty.gaps[0].code == "KG_EMPTY_SCOPE"
    unk = verify_slotting_paths(nodes, edges, ["S1", "NOPE"])
    assert unk.status == "FAIL_CLOSED"
    assert [g.code for g in unk.gaps] == ["KG_UNKNOWN_NODE"]
    revoked = tuple(
        n.model_copy(update={"status": "REVOKED"}) if n.node_id == "S1" else n for n in nodes
    )
    assert verify_slotting_paths(revoked, edges, ["S1"]).status == "FAIL_CLOSED"


def test_k8_unassigned_sku_refuted() -> None:
    nodes, edges = _graph([_sku("S1"), _sku("S2")], [_bin("B1")], [("S1", "B1")])
    v = verify_slotting_paths(nodes, edges, ["S1", "S2"])
    assert v.status == "REJECTED"
    assert [(g.code, g.node_id) for g in v.gaps] == [("KG_SKU_UNASSIGNED", "S2")]
    assert v.unsat_core == ("KG_SKU_UNASSIGNED:S2",)


def test_k9_zone_incompatible_refuted() -> None:
    nodes, edges = _graph([_sku("S1", TempZone.FROZEN)], [_bin("B1")], [("S1", "B1")])
    v = verify_slotting_paths(nodes, edges, ["S1"])
    assert v.status == "REJECTED"
    assert v.unsat_core == ("KG_SKU_ZONE_INCOMPATIBLE:S1",)
    assert v.gaps[0].code == "KG_SKU_ZONE_INCOMPATIBLE"


def test_k10_structural_gaps() -> None:
    nodes, edges = _graph([_sku("S1")], [_bin("B1")], [("S1", "B1")])
    dangling = (*edges, KGEdge(src_id="S1", dst_id="GHOST"))
    v = verify_slotting_paths(nodes, dangling, ["S1"])
    assert v.status == "REJECTED"
    assert "KG_DANGLING_EDGE" in {g.code for g in v.gaps}
    reversed_edge = (KGEdge(src_id="B1", dst_id="S1"),)
    v2 = verify_slotting_paths(nodes, reversed_edge, ["S1"])
    codes = {g.code for g in v2.gaps}
    assert {"KG_EDGE_TYPE_VIOLATION", "KG_SKU_UNASSIGNED"} <= codes


# H2 / H4: Hypothesis ---------------------------------------------------------

_zone = st.sampled_from(ZONES)


@settings(max_examples=40, deadline=None)
@given(
    sku_zones=st.lists(_zone, min_size=1, max_size=5),
    bin_zones=st.lists(_zone, min_size=1, max_size=4),
    data=st.data(),
)
def test_h2_verdict_matches_oracle_and_is_deterministic(
    sku_zones: list[TempZone], bin_zones: list[TempZone], data: st.DataObject
) -> None:
    skus = [_sku(f"S{i}", z) for i, z in enumerate(sku_zones)]
    bins = [_bin(f"B{i}", z) for i, z in enumerate(bin_zones)]
    pairs: list[tuple[str, str]] = []
    for s in skus:
        for b in data.draw(st.lists(st.sampled_from(bins), max_size=2)):
            pairs.append((s.sku_id, b.bin_id))
    nodes, edges = _graph(skus, bins, pairs)
    scope = [s.sku_id for s in skus]
    v = verify_slotting_paths(nodes, edges, scope)
    zone_of = {b.bin_id: b.temp_zone for b in bins}
    expected_ok = all(
        any(p[0] == s.sku_id for p in set(pairs))
        and all(zone_of[b] == s.temp_zone for sid, b in set(pairs) if sid == s.sku_id)
        for s in skus
    )
    assert (v.status == "PROVEN") == expected_ok
    assert v == verify_slotting_paths(nodes, tuple(reversed(edges)), scope[::-1])


@settings(max_examples=40, deadline=None)
@given(
    ids=st.lists(
        st.text(alphabet="ABCDEFGH", min_size=1, max_size=3),
        min_size=1,
        max_size=5,
        unique=True,
    )
)
def test_h4_unknown_scope_always_fail_closed(ids: list[str]) -> None:
    nodes, edges = _graph([_sku("S1")], [_bin("B1")], [("S1", "B1")])
    v = verify_slotting_paths(nodes, edges, [f"X-{i}" for i in ids])
    assert v.status == "FAIL_CLOSED"
    assert {g.code for g in v.gaps} == {"KG_UNKNOWN_NODE"}
    assert v.unsat_core == ()
