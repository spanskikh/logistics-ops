"""SCM domain models, Z3 invariants (LOG-SCM-*), and DuckDB analytics."""

from logistics_ops.domains.scm.models import (
    EchelonStockState,
    ReplenishmentProposal,
    ScmPlanInput,
    SupplierSlaSpec,
)
from logistics_ops.domains.scm.verifier import (
    query_scm_duckdb_summary,
    verify_scm_plan,
)

__all__ = [
    "EchelonStockState",
    "ReplenishmentProposal",
    "ScmPlanInput",
    "SupplierSlaSpec",
    "query_scm_duckdb_summary",
    "verify_scm_plan",
]
