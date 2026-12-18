"""Cluster Z3 memory budget, 32-tool MCP disjointness, and CycloneDX SBOM gate."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pytest
import z3
from fastmcp import Client

from logistics_ops import MCP_TOOL_NAMES, create_mcp_server, run_offline_demo
from logistics_ops.sbom import sanitize_sbom_file
from logistics_ops.store import DuckDBAuditStore

REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_MANIFEST_PATH = (
    Path(__file__).resolve().parents[2] / "spanskikh" / "cluster_manifest.json"
)
HIPPO_BUDGET_GB = 24
RHINO_BUDGET_GB = 16
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_CR050_SELF_VERSION_FLOOR = "2.1.0"

# NOTE: Standalone CI/Docker fallback floor matching spanskikh/cluster_manifest.json
# so single-repo runs stay self-contained without depending on sandbox-init.
_FALLBACK_MANIFEST: dict[str, Any] = {
    "schema_version": "1.0.0",
    "total_disjoint_tools": 32,
    "repos": {
        "sandbox-init": {
            "role": "orchestrator_mcp",
            "version": "1.4.0",
            "mcp_tools": (
                "check_cluster_allocation",
                "check_cluster_plan",
                "record_node_memory_telemetry",
                "synthesize_valid_allocation",
            ),
        },
        "abstract-ops": {
            "role": "product_mcp",
            "version": "2.1.0",
            "mcp_tools": (
                "abstract_verify_cbom_pqc_readiness",
                "audit_policy_ruleset",
                "synthesize_verified_policy",
            ),
        },
        "interview-ops": {
            "role": "product_mcp",
            "version": "1.1.0",
            "mcp_tools": (
                "audit_cv_proposal",
                "generate_verified_cv_claims",
                "hybrid_search_ssot",
            ),
        },
        "hostel-ops": {
            "role": "product_mcp",
            "version": "1.1.0",
            "mcp_tools": (
                "audit_hostel_checkin",
                "ingest_operator_checkin_note",
                "mark_bed_cleaned",
            ),
        },
        "logistics-ops": {
            "role": "product_mcp",
            "version": "2.1.0",
            "mcp_tools": (
                "apply_order_webhook",
                "classify_customs",
                "logistics_verify_expedition_manifest",
                "logistics_verify_scm_plan",
                "logistics_verify_warehouse_flow",
                "plan_delivery_route",
                "query_audit_trail",
                "reconcile_inbound",
                "run_order_pipeline",
                "verify_slotting",
            ),
        },
        "telemetry-ops": {
            "role": "product_mcp",
            "version": "0.2.0",
            "mcp_tools": (
                "telemetry_get_cell_topology",
                "telemetry_query_bitemporal_state",
                "telemetry_run_chaos_simulation",
                "telemetry_verify_cell_state",
                "telemetry_verify_gate_occupancy",
            ),
        },
        "fin-ops": {
            "role": "product_mcp",
            "version": "0.1.0",
            "mcp_tools": (
                "fin_get_capital_efficiency_report",
                "fin_replay_threshold_session",
                "fin_verify_lob_invariants",
                "fin_verify_workflow_rbac",
            ),
        },
    },
}

_CLUSTER_NODE_BUDGETS: dict[str, tuple[str, int, int, int]] = {
    "sandbox-init": ("hippo", 8, 2, 4),
    "abstract-ops": ("hippo", 4, 1, 4),
    "interview-ops": ("hippo", 3, 1, 4),
    "hostel-ops": ("rhino", 0, 4, 3),
    "logistics-ops": ("rhino", 0, 1, 3),
    "telemetry-ops": ("rhino", 0, 1, 3),
    "fin-ops": ("rhino", 0, 1, 3),
}


@dataclass(frozen=True)
class ServiceContract:
    """Immutable node RAM allocation and MCP tool registry for one cluster repo.

    Attributes:
        name: Canonical cluster repository name.
        node: Target host node (hippo or rhino).
        llm_ram_gb: LLM RAM allocation in GiB.
        db_ram_gb: Database RAM allocation in GiB.
        reserve_gb: Host OS memory reserve in GiB.
        tools: Disjoint FastMCP tool names exposed by the service.
    """

    name: str
    node: str
    llm_ram_gb: int
    db_ram_gb: int
    reserve_gb: int
    tools: tuple[str, ...]


def _parse_semver(version: str) -> tuple[int, int, int]:
    """Parse strict MAJOR.MINOR.PATCH SemVer into a comparable 3-int tuple.

    Args:
        version: Raw SemVer string to validate and parse.

    Returns:
        Comparable tuple of (major, minor, patch) integers.

    Raises:
        AssertionError: If version does not match strict MAJOR.MINOR.PATCH.
    """
    match = SEMVER_RE.fullmatch(version.strip())
    assert match is not None, f"Invalid strict SemVer version: {version!r}"
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _assert_version_compatible(
    actual_version: str,
    expected_version: str,
    source: Literal["live", "fallback"],
    *,
    repo_name: str = "repo",
) -> None:
    """Enforce exact SemVer match on live manifest or floor on fallback.

    Args:
        actual_version: Observed version string from pyproject.toml or fixture.
        expected_version: Expected version string from manifest or fallback.
        source: Provenance mode ("live" for ==, "fallback" for >= floor).
        repo_name: Repository label included in failure diagnostics.

    Raises:
        AssertionError: If either version is invalid SemVer, source is invalid,
            or the compatibility check fails.
    """
    assert source in ("live", "fallback"), f"Unsupported source: {source!r}"
    actual_sv = _parse_semver(actual_version)
    expected_sv = _parse_semver(expected_version)
    if source == "live":
        assert actual_sv == expected_sv, (
            f"{repo_name}: pyproject {actual_version!r} != "
            f"manifest {expected_version!r}"
        )
    else:
        assert actual_sv >= expected_sv, (
            f"{repo_name}: pyproject {actual_version!r} < "
            f"fallback floor {expected_version!r}"
        )


def _load_cluster_manifest_with_source(
    manifest_path: Path | None = None,
) -> tuple[dict[str, Any], Literal["live", "fallback"]]:
    """Load cluster_manifest.json via stdlib json with provenance tag.

    Args:
        manifest_path: Optional override path to cluster_manifest.json.

    Returns:
        Tuple of (validated manifest dictionary, "live" or "fallback").

    Raises:
        AssertionError: If an existing manifest file fails fail-closed checks.
    """
    target = _DEFAULT_MANIFEST_PATH if manifest_path is None else manifest_path
    if not target.is_file():
        return (_FALLBACK_MANIFEST, "fallback")

    raw: object = json.loads(target.read_text(encoding="utf-8"))
    assert isinstance(raw, dict), f"Manifest root must be a JSON object: {target}"
    assert all(isinstance(k, str) for k in raw), "Manifest keys must be strings"
    # INVARIANT: Narrow keys and required fields explicitly for mypy --strict.
    manifest: dict[str, Any] = {str(k): v for k, v in raw.items()}
    schema_version = manifest.get("schema_version")
    assert isinstance(schema_version, str) and schema_version == "1.0.0"
    total_tools = manifest.get("total_disjoint_tools")
    assert isinstance(total_tools, int) and not isinstance(total_tools, bool)
    repos = manifest.get("repos")
    assert isinstance(repos, dict)
    for svc_name in _CLUSTER_NODE_BUDGETS:
        assert svc_name in repos, f"Manifest missing service: {svc_name}"
        entry = repos[svc_name]
        assert isinstance(entry, dict), f"Malformed repo entry: {svc_name}"
        ver = entry.get("version")
        assert isinstance(ver, str), f"Missing version for {svc_name}"
        _parse_semver(ver)
        raw_tools = entry.get("mcp_tools")
        assert isinstance(raw_tools, (list, tuple))
        assert all(isinstance(t, str) for t in raw_tools)
    return (manifest, "live")


def _load_cluster_manifest(manifest_path: Path | None = None) -> dict[str, Any]:
    """Load cluster_manifest.json via stdlib json, falling back when absent.

    Args:
        manifest_path: Optional override path to cluster_manifest.json.

    Returns:
        Validated manifest dictionary with schema_version, total_disjoint_tools,
        and repos entries.

    Raises:
        AssertionError: If an existing manifest file fails fail-closed checks.
    """
    return _load_cluster_manifest_with_source(manifest_path)[0]


def _build_cluster_contracts(
    manifest: dict[str, Any],
) -> tuple[ServiceContract, ...]:
    """Build deterministic ServiceContract entries from a cluster manifest.

    Args:
        manifest: Validated cluster manifest dictionary.

    Returns:
        Ordered tuple of ServiceContract objects for all non-governance repos.

    Raises:
        AssertionError: If a non-governance repo lacks a RAM budget mapping or
            has malformed tool entries.
    """
    repos = manifest.get("repos")
    assert isinstance(repos, dict)
    non_gov_repos: set[str] = set()
    for repo_name, entry in repos.items():
        assert isinstance(repo_name, str) and isinstance(entry, dict)
        if entry.get("role") != "governance_hub":
            non_gov_repos.add(repo_name)

    missing_budgets = non_gov_repos - set(_CLUSTER_NODE_BUDGETS)
    assert not missing_budgets, f"Unmapped cluster RAM budgets: {missing_budgets}"

    contracts: list[ServiceContract] = []
    for svc_name, (node, llm_gb, db_gb, res_gb) in _CLUSTER_NODE_BUDGETS.items():
        assert svc_name in repos, f"Manifest missing service: {svc_name}"
        entry = repos[svc_name]
        assert isinstance(entry, dict)
        raw_tools = entry.get("mcp_tools")
        assert isinstance(raw_tools, (list, tuple))
        assert all(isinstance(t, str) for t in raw_tools)
        contracts.append(
            ServiceContract(
                name=svc_name,
                node=node,
                llm_ram_gb=llm_gb,
                db_ram_gb=db_gb,
                reserve_gb=res_gb,
                tools=tuple(raw_tools),
            )
        )
    return tuple(contracts)


def _verify_cluster_budget_z3(
    contracts: tuple[ServiceContract, ...],
) -> z3.CheckSatResult:
    """Verify hippo (24 GiB) and rhino (16 GiB) RAM budgets with Z3 SMT.

    Args:
        contracts: Cluster service contracts to check jointly.

    Returns:
        Z3 satisfiability result (z3.sat when within hardware budgets).
    """
    solver = z3.Solver()
    hippo_svcs = [c for c in contracts if c.node == "hippo"]
    rhino_svcs = [c for c in contracts if c.node == "rhino"]
    hippo_used = sum((c.llm_ram_gb + c.db_ram_gb for c in hippo_svcs), z3.IntVal(0))
    rhino_used = sum((c.llm_ram_gb + c.db_ram_gb for c in rhino_svcs), z3.IntVal(0))
    hippo_res = max((c.reserve_gb for c in hippo_svcs), default=4)
    rhino_res = max((c.reserve_gb for c in rhino_svcs), default=3)
    solver.add(hippo_used + z3.IntVal(hippo_res) <= z3.IntVal(HIPPO_BUDGET_GB))
    solver.add(rhino_used + z3.IntVal(rhino_res) <= z3.IntVal(RHINO_BUDGET_GB))
    return solver.check()


def _extract_expected_tools_from_test(test_file: Path) -> set[str]:
    """Extract EXPECTED_TOOLS dict keys via AST from a sibling contract test.

    Args:
        test_file: Path to a sibling tests/test_mcp_contracts.py module.

    Returns:
        Set of tool names declared in EXPECTED_TOOLS.

    Raises:
        AssertionError: If EXPECTED_TOOLS is absent from test_file.
    """
    tree = ast.parse(test_file.read_text(encoding="utf-8"))
    for node in tree.body:
        targets: list[ast.expr] = []
        val: ast.expr | None = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets, val = [node.target], node.value
        elif isinstance(node, ast.Assign):
            targets, val = node.targets, node.value
        if any(isinstance(t, ast.Name) and t.id == "EXPECTED_TOOLS" for t in targets):
            if isinstance(val, ast.Dict):
                return {
                    k.value
                    for k in val.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                }
    raise AssertionError(f"EXPECTED_TOOLS not found in {test_file}")


def _extract_mcp_tool_names(mod_file: Path) -> set[str]:
    """Extract MCP tool names via AST from MCP_TOOL_NAMES or @*.tool decorators.

    Args:
        mod_file: Path to a sibling mcp_server.py module.

    Returns:
        Set of declared MCP tool names without executing sibling code.

    Raises:
        AssertionError: If neither MCP_TOOL_NAMES nor @*.tool functions exist.
    """
    tree = ast.parse(mod_file.read_text(encoding="utf-8"))
    for node in tree.body:
        targets: list[ast.expr] = []
        val: ast.expr | None = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets, val = [node.target], node.value
        elif isinstance(node, ast.Assign):
            targets, val = node.targets, node.value
        if any(isinstance(t, ast.Name) and t.id == "MCP_TOOL_NAMES" for t in targets):
            if isinstance(val, (ast.Tuple, ast.List)):
                return {
                    el.value
                    for el in val.elts
                    if isinstance(el, ast.Constant) and isinstance(el.value, str)
                }
    # NOTE: Fallback for decorator-only FastMCP servers (e.g., telemetry-ops).
    decorated: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                func_node = dec.func if isinstance(dec, ast.Call) else dec
                if isinstance(func_node, ast.Attribute) and func_node.attr == "tool":
                    decorated.add(node.name)
    if decorated:
        return decorated
    raise AssertionError(f"MCP_TOOL_NAMES not found in {mod_file}")


@pytest.mark.ac("AC-01")
async def test_cross_cluster_z3_budget_and_seven_tool_disjointness() -> None:
    """Verify cluster Z3 RAM budgets, 32-tool disjointness, and live 10-tool MCP."""
    manifest, source = _load_cluster_manifest_with_source()
    expected_source = "live" if _DEFAULT_MANIFEST_PATH.is_file() else "fallback"
    assert source == expected_source
    sb_ver = str(manifest["repos"]["sandbox-init"]["version"])
    assert _parse_semver(sb_ver) >= (1, 0, 0)

    contracts = _build_cluster_contracts(manifest)
    assert len(contracts) == 7
    assert _verify_cluster_budget_z3(contracts) == z3.sat

    overloaded_rhino = (
        *contracts,
        ServiceContract("overflow-rhino", "rhino", 0, 10, 3, ("overflow_tool",)),
    )
    assert _verify_cluster_budget_z3(overloaded_rhino) == z3.unsat

    overloaded_hippo = (
        *contracts,
        ServiceContract("overflow-hippo", "hippo", 6, 2, 4, ("extra_tool",)),
    )
    assert _verify_cluster_budget_z3(overloaded_hippo) == z3.unsat

    expected_total = manifest["total_disjoint_tools"]
    assert isinstance(expected_total, int)
    assert len(MCP_TOOL_NAMES) == 10
    all_tools = [tool for svc in contracts for tool in svc.tools]
    assert len(all_tools) == len(set(all_tools)) == expected_total == 32

    with DuckDBAuditStore(":memory:") as store:
        server = create_mcp_server(audit_store=store)
        async with Client(server) as client:
            listed = await client.list_tools()
            registered = {tool.name for tool in listed}
    assert registered == set(MCP_TOOL_NAMES)

    for svc in contracts:
        candidate = REPO_ROOT.parent / svc.name
        if not candidate.is_dir():
            continue
        meta = tomllib.loads((candidate / "pyproject.toml").read_text(encoding="utf-8"))
        actual_version = str(meta["project"]["version"])
        expected_version = str(manifest["repos"][svc.name]["version"])
        _assert_version_compatible(
            actual_version, expected_version, source, repo_name=svc.name
        )
        assert meta["project"]["requires-python"] == ">=3.12"
        mcp_test = candidate / "tests" / "test_mcp_contracts.py"
        if mcp_test.is_file():
            actual_tools = _extract_expected_tools_from_test(mcp_test)
        else:
            pkg = svc.name.replace("-", "_")
            actual_tools = _extract_mcp_tool_names(
                candidate / "src" / pkg / "mcp_server.py"
            )
        assert actual_tools == set(svc.tools)


@pytest.mark.ac("AC-02")
def test_cluster_manifest_standalone_fallback_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify standalone CI fallback, forward SemVer floors, and live parity."""
    real_manifest_path = _DEFAULT_MANIFEST_PATH
    missing_path = tmp_path / "missing_manifest.json"
    monkeypatch.setattr(
        sys.modules[__name__], "_DEFAULT_MANIFEST_PATH", missing_path
    )
    fallback, fb_source = _load_cluster_manifest_with_source()
    assert fb_source == "fallback"
    assert fallback["schema_version"] == "1.0.0"
    assert fallback["total_disjoint_tools"] == 32
    contracts = _build_cluster_contracts(fallback)
    assert len(contracts) == 7
    assert _verify_cluster_budget_z3(contracts) == z3.sat

    all_tools = [tool for svc in contracts for tool in svc.tools]
    assert len(all_tools) == len(set(all_tools)) == 32

    fb_sb_ver = str(fallback["repos"]["sandbox-init"]["version"])
    assert _parse_semver(fb_sb_ver) >= (1, 0, 0)
    # INVARIANT: Standalone fallback accepts future minor/major bumps (>= floor).
    _assert_version_compatible("1.9.0", fb_sb_ver, "fallback", repo_name="sandbox-init")
    _assert_version_compatible("2.0.0", fb_sb_ver, "fallback", repo_name="sandbox-init")

    # NOTE: Synthetic live manifest confirms dynamic resolution without hardcoding.
    bumped_repos = {
        name: {**entry, "mcp_tools": list(entry["mcp_tools"])}
        for name, entry in fallback["repos"].items()
    }
    bumped_repos["sandbox-init"]["version"] = "1.9.0"
    bumped_path = tmp_path / "bumped_manifest.json"
    bumped_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "total_disjoint_tools": 32,
                "repos": bumped_repos,
            }
        ),
        encoding="utf-8",
    )
    bumped, bumped_src = _load_cluster_manifest_with_source(bumped_path)
    assert bumped_src == "live"
    assert bumped["repos"]["sandbox-init"]["version"] == "1.9.0"
    _assert_version_compatible("1.9.0", "1.9.0", "live", repo_name="sandbox-init")
    with pytest.raises(AssertionError):
        _assert_version_compatible("1.3.0", "1.9.0", "live", repo_name="sandbox-init")

    # INVARIANT: Regressions below floor and malformed SemVer strings fail closed.
    with pytest.raises(AssertionError):
        _assert_version_compatible(
            "0.9.0", fb_sb_ver, "fallback", repo_name="sandbox-init"
        )
    for bad_ver in ("1.0", "1.4", "v1.0.0", ""):
        with pytest.raises(AssertionError, match="Invalid strict SemVer"):
            _assert_version_compatible(
                bad_ver, fb_sb_ver, "fallback", repo_name="sandbox-init"
            )

    if real_manifest_path.is_file():
        live, live_source = _load_cluster_manifest_with_source(real_manifest_path)
        assert live_source == "live"
        assert fallback["total_disjoint_tools"] == live["total_disjoint_tools"]
        for svc_name in _CLUSTER_NODE_BUDGETS:
            fb_repo = fallback["repos"][svc_name]
            live_repo = live["repos"][svc_name]
            assert _parse_semver(str(live_repo["version"])) >= _parse_semver(
                str(fb_repo["version"])
            )
            assert set(fb_repo["mcp_tools"]) == set(live_repo["mcp_tools"])


@pytest.mark.ac("AC-03")
def test_extract_mcp_tool_names_supports_decorators(tmp_path: Path) -> None:
    """Verify AST tool extraction for MCP_TOOL_NAMES and @*.tool decorators."""
    const_mod = tmp_path / "const_mod.py"
    const_mod.write_text(
        'MCP_TOOL_NAMES = ("tool_alpha", "tool_beta")\n',
        encoding="utf-8",
    )
    assert _extract_mcp_tool_names(const_mod) == {"tool_alpha", "tool_beta"}

    dec_mod = tmp_path / "dec_mod.py"
    dec_mod.write_text(
        "@mcp.tool()\n"
        "def sync_tool() -> None:\n"
        "    pass\n\n"
        "@server.tool\n"
        "async def async_tool() -> None:\n"
        "    pass\n\n"
        "def undecorated_helper() -> int:\n"
        "    return 1\n",
        encoding="utf-8",
    )
    assert _extract_mcp_tool_names(dec_mod) == {"sync_tool", "async_tool"}

    empty_mod = tmp_path / "empty_mod.py"
    empty_mod.write_text("def helper() -> int:\n    return 1\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="MCP_TOOL_NAMES not found"):
        _extract_mcp_tool_names(empty_mod)

    telemetry_mod = (
        REPO_ROOT.parent / "telemetry-ops" / "src" / "telemetry_ops" / "mcp_server.py"
    )
    if telemetry_mod.is_file():
        expected_telemetry = set(
            _FALLBACK_MANIFEST["repos"]["telemetry-ops"]["mcp_tools"]
        )
        assert _extract_mcp_tool_names(telemetry_mod) == expected_telemetry


@pytest.mark.ac("AC-03")
def test_manifest_fail_closed_and_cr050_sibling_version_sync(tmp_path: Path) -> None:
    """Verify fail-closed manifest parsing and CR-050 CAPA-025 version bump."""
    bad_json = tmp_path / "non_object.json"
    bad_json.write_text("[]", encoding="utf-8")
    with pytest.raises(AssertionError, match="JSON object"):
        _load_cluster_manifest_with_source(bad_json)

    bad_ver_repos = {
        name: {**entry, "mcp_tools": list(entry["mcp_tools"])}
        for name, entry in _FALLBACK_MANIFEST["repos"].items()
    }
    bad_ver_repos["sandbox-init"]["version"] = "v1.4.0"
    bad_ver_path = tmp_path / "bad_semver.json"
    bad_ver_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "total_disjoint_tools": 32,
                "repos": bad_ver_repos,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="Invalid strict SemVer"):
        _load_cluster_manifest_with_source(bad_ver_path)

    missing_svc_repos = {
        name: {**entry, "mcp_tools": list(entry["mcp_tools"])}
        for name, entry in _FALLBACK_MANIFEST["repos"].items()
        if name != "telemetry-ops"
    }
    missing_svc_path = tmp_path / "missing_svc.json"
    missing_svc_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0.0",
                "total_disjoint_tools": 32,
                "repos": missing_svc_repos,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="Manifest missing service"):
        _load_cluster_manifest_with_source(missing_svc_path)

    meta = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    self_name = str(meta["project"]["name"])
    actual_ver = str(meta["project"]["version"])
    assert _parse_semver(actual_ver) >= _parse_semver(_CR050_SELF_VERSION_FLOOR), (
        f"{self_name}: pyproject {actual_ver!r} < CR-050 floor "
        f"{_CR050_SELF_VERSION_FLOOR!r}"
    )
    manifest, source = _load_cluster_manifest_with_source()
    expected_ver = str(manifest["repos"][self_name]["version"])
    _assert_version_compatible(actual_ver, expected_ver, source, repo_name=self_name)


def test_offline_demo_api_and_cli_entrypoint() -> None:
    summary = run_offline_demo(":memory:")
    assert summary["mode"] == "offline_demo"
    assert summary["sat_order"]["completed"] is True
    assert summary["sat_order"]["final_state"] == "LINEHAUL_IN_TRANSIT"
    assert summary["unsat_counterexample"]["completed"] is False
    assert summary["unsat_counterexample"]["halted_stage"] == "customs_clearance"
    assert summary["unsat_counterexample"]["final_state"] == "HOLD_CUSTOMS"
    assert any(
        "TEXTILE_COMPOSITION_NOT_100" in lbl
        for lbl in summary["unsat_counterexample"]["unsat_core"]
    )
    assert summary["duckdb_audit_rows"] >= 5

    proc = subprocess.run(
        [sys.executable, "-m", "logistics_ops.mcp_server", "--offline-demo"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["sat_order"]["completed"] is True
    assert cli_payload["unsat_counterexample"]["completed"] is False


def test_cyclonedx_sbom_reproducibility_and_hygiene(tmp_path: Path) -> None:
    cdx_bin = Path(sys.executable).parent / "cyclonedx-py"
    if not cdx_bin.is_file():
        pytest.skip("cyclonedx-py not installed in active interpreter")

    normalized: list[list[tuple[str, str, str]]] = []
    for idx in (1, 2):
        out = tmp_path / f"sbom_{idx}.cdx.json"
        subprocess.run(
            [str(cdx_bin), "environment", "-o", str(out)],
            cwd=REPO_ROOT,
            check=True,
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "logistics_ops.sbom",
                "--input",
                str(out),
                "--output",
                str(out),
                "--verify",
                "--format",
                "summary",
            ],
            cwd=REPO_ROOT,
            check=True,
        )
        bom = json.loads(out.read_text(encoding="utf-8"))
        sanitized = json.dumps(bom, sort_keys=True)
        assert "/home/" not in sanitized and "/Users/" not in sanitized
        assert "file://" not in sanitized
        assert bom["bomFormat"] == "CycloneDX"
        comps = sorted(
            (c["name"], c.get("version", ""), c.get("purl", ""))
            for c in bom["components"]
        )
        names = {c[0] for c in comps}
        assert {"pydantic", "z3-solver", "duckdb", "fastmcp", "httpx"}.issubset(names)
        normalized.append(comps)

    assert normalized[0] == normalized[1]


def test_sbom_sanitizer_strips_pep610_file_refs(tmp_path: Path) -> None:
    raw_bom = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "components": [
            {
                "name": pkg,
                "version": "2.0.0",
                "purl": f"pkg:pypi/{pkg}@2.0.0",
                "externalReferences": [
                    {"type": "distribution", "url": "file:///opt/local/repo"},
                    {"type": "website", "url": "https://example.org"},
                ],
            }
            for pkg in ("pydantic", "z3-solver", "duckdb", "fastmcp", "httpx")
        ],
    }
    in_path = tmp_path / "raw.cdx.json"
    out_path = tmp_path / "clean.cdx.json"
    in_path.write_text(json.dumps(raw_bom), encoding="utf-8")

    report = sanitize_sbom_file(in_path, out_path, verify=True)
    assert report.verified is True
    assert report.removed_file_refs == 5
    assert report.remaining_external_refs == 5
    cleaned_text = out_path.read_text(encoding="utf-8")
    assert "file://" not in cleaned_text
