"""DuckDB persistence for the FEAT-025 slotting knowledge graph."""

from __future__ import annotations

import threading
from collections.abc import Iterable
from pathlib import Path
from types import TracebackType

import duckdb

from logistics_ops.kag_contracts import KGEdge, KGNode, PathVerdict
from logistics_ops.models import TempZone
from logistics_ops.store import AuditStoreError

_DDL = (
    "CREATE TABLE IF NOT EXISTS kg_nodes (node_id VARCHAR PRIMARY KEY, "
    "kind VARCHAR NOT NULL, label VARCHAR NOT NULL, "
    "status VARCHAR NOT NULL, temp_zone VARCHAR NOT NULL)",
    "CREATE TABLE IF NOT EXISTS kg_edges (src_id VARCHAR NOT NULL, "
    "dst_id VARCHAR NOT NULL, kind VARCHAR NOT NULL, "
    "PRIMARY KEY (src_id, dst_id, kind))",
    "CREATE TABLE IF NOT EXISTS kg_verdicts (verdict_id VARCHAR PRIMARY KEY, "
    "graph_sha256 VARCHAR NOT NULL, status VARCHAR NOT NULL, "
    "payload_json VARCHAR NOT NULL)",
)


class KnowledgeGraphError(AuditStoreError):
    """Raised on knowledge-graph store failures."""


class KnowledgeGraphStore:
    """Thread-safe DuckDB store for KG nodes, edges and verdicts."""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        target = str(db_path)
        if target != ":memory:":
            Path(target).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._closed = False
        try:
            self._conn = duckdb.connect(target)
            for ddl in _DDL:
                self._conn.execute(ddl)
        except duckdb.Error as exc:
            raise KnowledgeGraphError(f"DuckDB init failed: {exc}") from exc

    def _ensure_open(self) -> None:
        if self._closed:
            raise KnowledgeGraphError("KnowledgeGraphStore connection is closed.")

    def __enter__(self) -> KnowledgeGraphStore:
        self._ensure_open()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def upsert_node(self, node: KGNode) -> None:
        """Insert or replace a node."""
        self._ensure_open()
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO kg_nodes VALUES (?, ?, ?, ?, ?)",
                    [
                        node.node_id,
                        node.kind,
                        node.label,
                        node.status,
                        node.temp_zone.value,
                    ],
                )
            except duckdb.Error as exc:
                raise KnowledgeGraphError(f"upsert_node failed: {exc}") from exc

    def upsert_edge(self, edge: KGEdge) -> None:
        """Insert an edge idempotently (dangling edges are allowed by design)."""
        self._ensure_open()
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO kg_edges VALUES (?, ?, ?)",
                    [edge.src_id, edge.dst_id, edge.kind],
                )
            except duckdb.Error as exc:
                raise KnowledgeGraphError(f"upsert_edge failed: {exc}") from exc

    def delete_node(self, node_id: str) -> bool:
        """Delete a node and its incident edges; return True if it existed."""
        self._ensure_open()
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM kg_nodes WHERE node_id = ?", [node_id]
                ).fetchone()
                existed = bool(row and row[0])
                self._conn.execute("BEGIN TRANSACTION")
                self._conn.execute(
                    "DELETE FROM kg_edges WHERE src_id = ? OR dst_id = ?",
                    [node_id, node_id],
                )
                self._conn.execute("DELETE FROM kg_nodes WHERE node_id = ?", [node_id])
                self._conn.execute("COMMIT")
            except duckdb.Error as exc:
                try:
                    self._conn.execute("ROLLBACK")
                except duckdb.Error:
                    pass
                raise KnowledgeGraphError(f"delete_node failed: {exc}") from exc
        return existed

    def load_graph(self) -> tuple[tuple[KGNode, ...], tuple[KGEdge, ...]]:
        """Load all nodes and edges in deterministic sorted order."""
        self._ensure_open()
        with self._lock:
            try:
                node_rows = self._conn.execute(
                    "SELECT node_id, kind, label, status, temp_zone FROM kg_nodes ORDER BY node_id"
                ).fetchall()
                edge_rows = self._conn.execute(
                    "SELECT src_id, dst_id, kind FROM kg_edges ORDER BY src_id, dst_id, kind"
                ).fetchall()
            except duckdb.Error as exc:
                raise KnowledgeGraphError(f"load_graph failed: {exc}") from exc
        nodes = tuple(
            KGNode.model_validate(
                {
                    "node_id": r[0],
                    "kind": r[1],
                    "label": r[2],
                    "status": r[3],
                    "temp_zone": TempZone(r[4]),
                }
            )
            for r in node_rows
        )
        edges = tuple(
            KGEdge.model_validate({"src_id": r[0], "dst_id": r[1], "kind": r[2]}) for r in edge_rows
        )
        return nodes, edges

    def record_verdict(self, verdict: PathVerdict) -> None:
        """Persist a verdict idempotently, keyed by its canonical JSON hash."""
        import hashlib

        self._ensure_open()
        payload = verdict.model_dump_json()
        vid = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT OR IGNORE INTO kg_verdicts VALUES (?, ?, ?, ?)",
                    [vid, verdict.graph_sha256, verdict.status, payload],
                )
            except duckdb.Error as exc:
                raise KnowledgeGraphError(f"record_verdict failed: {exc}") from exc

    def load_verdicts(self) -> tuple[PathVerdict, ...]:
        """Return stored verdicts ordered by verdict id."""
        self._ensure_open()
        with self._lock:
            rows: Iterable[tuple[str]] = self._conn.execute(
                "SELECT payload_json FROM kg_verdicts ORDER BY verdict_id"
            ).fetchall()
        return tuple(PathVerdict.model_validate_json(r[0]) for r in rows)

    def close(self) -> None:
        """Close the connection (idempotent)."""
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True
