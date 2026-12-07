from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from usury.agent_output import (
    build_context_pack,
    format_analysis_jsonl,
    format_diff_jsonl,
    query_target,
    serialize_analysis_agent,
    suggest_remediation,
    verify_diff_change,
)
from usury.calibration import BaselineComparison, CalibrationReport, ScoredHotspot
from usury.config import UsuryConfig
from usury.coverage import FileCoverage
from usury.diff import DiffImpactReport, MissingPartnerWarning, TouchedFileImpact
from usury.mcp_server import MCP_PROTOCOL_VERSION, UsuryMCPServer
from usury.pipeline import AnalysisResult, DiffPipelineResult


@dataclass
class _Snap:
    path: str
    language: str = "python"
    commits: int = 40
    churn_lines: int = 800
    authors: int = 9
    fix_commits: int = 12
    fix_ratio: float = 0.30
    early_rework_rate: float = 0.18
    early_rework_lines: int = 64
    out_coupled_partners: int = 2
    in_coupled_partners: int = 3
    coupling_cochanges: int = 32
    cross_boundary_cochanges: int = 18
    coupling_max_in_conf: float = 0.72
    sloc: int = 340
    cognitive_complexity: int = 62
    max_func_cognitive: int = 28
    worst_func_name: str = "reconcile_ledger"
    worst_func_line: int = 114
    cog_density: float = 0.18
    max_nesting: int = 5
    max_func_lines: int = 125
    func_count: int = 10
    satd_count: int = 1
    contract_decl_count: int = 0
    is_interface: bool = False


@dataclass
class _Pair:
    file_a: str
    file_b: str
    co_changes: int
    confidence_a_to_b: float
    confidence_b_to_a: float
    cross_boundary: bool = True


@dataclass
class _Delta:
    path: str
    before_sloc: int | None = 340
    after_sloc: int | None = 310
    before_max_func_cog: int | None = 28
    after_max_func_cog: int | None = 16
    after_worst_func_name: str | None = "reconcile_ledger"
    after_worst_func_line: int | None = 114
    before_cog: int | None = 62
    after_cog: int | None = 44
    before_max_nesting: int | None = 5
    after_max_nesting: int | None = 3
    is_interface: bool = False


def _sample_analysis(tmp_path: Path) -> AnalysisResult:
    cal = CalibrationReport(
        weights={
            "movement": 0.34,
            "complexity_peak": 0.26,
            "social_friction": 0.18,
            "blast_radius": 0.22,
        },
        pillar_rhos={
            "movement": 0.55,
            "complexity_peak": 0.48,
            "social_friction": 0.30,
            "blast_radius": 0.44,
        },
        sample_size=45,
        eval_sample_size=45,
        t2_total_fixes=70,
        shrinkage_lambda=0.60,
        backtest_rho=0.68,
        rho_ci_low=0.45,
        rho_ci_high=0.82,
        top20_bug_capture=0.52,
        capture_ci_low=0.35,
        capture_ci_high=0.69,
        lift_vs_random=2.6,
        ast_only_top20_capture=0.41,
        baselines=BaselineComparison(
            random_capture=0.20,
            loc_only_capture=0.35,
            static_ast_capture=0.41,
            churn_only_capture=0.45,
            fixed_prior_capture=0.50,
            usury_capture=0.52,
        ),
        validation_mode="rolling-oos",
        confidence="high",
        confidence_reason="rolling out-of-sample validated (N=45)",
        split_sha="deadbeef",
        t1_commits=400,
        t2_commits=300,
        t3_commits=300,
    )
    hs_core = ScoredHotspot(
        snapshot=_Snap(path="src/billing/core.py"),
        score=0.93,
        pillar_percentiles={
            "movement": 0.92,
            "complexity_peak": 0.96,
            "social_friction": 0.88,
            "blast_radius": 0.94,
        },
        dominant_pillar="complexity_peak",
        effective_weights=dict(cal.weights),
    )
    hs_port = ScoredHotspot(
        snapshot=_Snap(
            path="src/ports/billing.py",
            max_func_cognitive=0,
            cognitive_complexity=0,
            worst_func_name="",
            worst_func_line=0,
            early_rework_rate=0.05,
            early_rework_lines=5,
            is_interface=True,
        ),
        score=0.82,
        pillar_percentiles={
            "movement": 0.82,
            "complexity_peak": 0.0,
            "social_friction": 0.70,
            "blast_radius": 0.90,
        },
        dominant_pillar="blast_radius",
        is_interface=True,
        effective_weights={
            "movement": 0.4595,
            "complexity_peak": 0.0,
            "social_friction": 0.2432,
            "blast_radius": 0.2973,
        },
    )
    cov = {
        "src/billing/core.py": FileCoverage("src/billing/core.py", 200, 44, 0.22),
    }
    return AnalysisResult(
        repo_path=tmp_path,
        config=UsuryConfig(),
        total_commits=1000,
        elapsed_ms=250.0,
        calibration=cal,
        hotspots=[hs_core, hs_port],
        coupling_pairs=[
            _Pair("src/billing/core.py", "src/invoices/sync.py", 16, 0.72, 0.65, True),
        ],
        interface_paths={"src/ports/billing.py"},
        coverage_by_file=cov,
        coverage_source="coverage/lcov.info",
        blind_hotspots=[hs_core],
    )


def test_agent_json_jsonl_query_and_remediation(tmp_path: Path) -> None:
    res = _sample_analysis(tmp_path)
    payload = serialize_analysis_agent(res, top=5, focus="all")
    assert payload["schema_version"] == "1.0"
    assert payload["calibration"]["confidence"] == "high"
    assert payload["calibration"]["capture_ci_95"] == [0.35, 0.69]
    assert payload["hotspots"][0]["blind_hotspot"] is True
    assert payload["hotspots"][0]["coverage"] == 22.0

    jsonl = format_analysis_jsonl(payload)
    lines = [json.loads(line) for line in jsonl.splitlines()]
    assert lines[0]["type"] == "calibration"
    assert any(ev["type"] == "hotspot" for ev in lines)
    assert any(ev["type"] == "coupling" for ev in lines)

    # Query by function name and by suffix path
    by_fn = query_target(res, "reconcile_ledger")
    assert by_fn["matched"] == 1
    assert by_fn["results"][0]["path"] == "src/billing/core.py"

    by_path = query_target(res, "ports/billing.py")
    assert by_path["matched"] == 1
    assert by_path["results"][0]["role"] == "interface"

    # Evidence-backed remediation should put characterization tests first for blind hotspot
    plan = suggest_remediation(res, "#1")
    assert plan["found"] is True
    categories = [s["category"] for s in plan["remediation_plan"]]
    assert categories[0] == "characterization_tests"
    assert "reduce_complexity_peak" in categories
    assert "decouple_boundary" in categories

    # Interface remediation suggests contract stabilization
    iface_plan = suggest_remediation(res, "src/ports/billing.py")
    assert iface_plan["found"] is True
    assert iface_plan["remediation_plan"][0]["category"] == "stabilize_contract"


def test_verify_diff_closed_loop_verdicts_and_canon_events(tmp_path: Path) -> None:
    res = _sample_analysis(tmp_path)
    hs = res.hotspots[0]

    # Case 1: Refactoring reduced max_func_cognitive 28 -> 16 with zero missing partners -> improved
    improved_report = DiffImpactReport(
        base_ref="main",
        head_ref="feat/clean",
        touched_files=[
            TouchedFileImpact(
                path="src/billing/core.py",
                hotspot=hs,
                rank=1,
                is_essential=False,
                ast_delta=_Delta(path="src/billing/core.py", before_max_func_cog=28, after_max_func_cog=16),
                coverage=0.22,
                is_blind_hotspot=True,
            )
        ],
        missing_partners=[],
        critical_hotspot_hits=1,
        complexity_regressions=0,
        blind_hotspot_hits=1,
    )
    out_imp = verify_diff_change(DiffPipelineResult(res, improved_report, 12.0, 1))
    assert out_imp["verdict"] == "improved"
    assert out_imp["aggregate"]["net_max_func_cog_delta"] == -12
    assert len(out_imp["canon_events"]) >= 2
    assert out_imp["canon_events"][0]["entity_key"].startswith("learned:debt:")
    assert out_imp["canon_events"][0]["slot_type"] == "SINGLE_VALUED"

    jsonl_lines = [json.loads(line) for line in format_diff_jsonl(out_imp).splitlines()]
    assert jsonl_lines[0]["type"] == "verdict"
    assert any(ev["type"] == "canon_event" for ev in jsonl_lines)

    # Case 2: Complexity increased + missing coupled partner -> regressed
    regressed_report = DiffImpactReport(
        base_ref="main",
        head_ref="feat/messy",
        touched_files=[
            TouchedFileImpact(
                path="src/billing/core.py",
                hotspot=hs,
                rank=1,
                is_essential=False,
                ast_delta=_Delta(
                    path="src/billing/core.py",
                    before_max_func_cog=28,
                    after_max_func_cog=35,
                    before_cog=62,
                    after_cog=75,
                ),
            )
        ],
        missing_partners=[
            MissingPartnerWarning("src/billing/core.py", "src/invoices/sync.py", 16, 0.72)
        ],
        critical_hotspot_hits=1,
        complexity_regressions=1,
    )
    out_reg = verify_diff_change(DiffPipelineResult(res, regressed_report, 10.0, 1))
    assert out_reg["verdict"] == "regressed"
    assert out_reg["aggregate"]["missing_partner_count"] == 1

    # Case 3: Carpet-sweeping complexity into a newly created file cannot game verdict as "improved"
    carpet_sweep_report = DiffImpactReport(
        base_ref="main",
        head_ref="feat/carpet-sweep",
        touched_files=[
            TouchedFileImpact(
                path="src/billing/core.py",
                hotspot=hs,
                rank=1,
                is_essential=False,
                ast_delta=_Delta(
                    path="src/billing/core.py",
                    before_max_func_cog=28,
                    after_max_func_cog=3,
                    before_cog=40,
                    after_cog=10,
                    before_sloc=120,
                    after_sloc=40,
                ),
            ),
            TouchedFileImpact(
                path="src/billing/extracted_dump.py",
                hotspot=None,
                rank=None,
                is_essential=False,
                ast_delta=_Delta(
                    path="src/billing/extracted_dump.py",
                    before_max_func_cog=None,
                    after_max_func_cog=25,
                    before_cog=None,
                    after_cog=32,
                    before_sloc=None,
                    after_sloc=85,
                ),
            ),
        ],
        missing_partners=[],
        critical_hotspot_hits=1,
        complexity_regressions=0,
    )
    out_sweep = verify_diff_change(DiffPipelineResult(res, carpet_sweep_report, 10.0, 2))
    assert out_sweep["verdict"] == "regressed"
    assert out_sweep["aggregate"]["net_max_func_cog_delta"] == 0
    assert out_sweep["aggregate"]["net_total_cog_delta"] == 2
    assert out_sweep["aggregate"]["complexity_regressions"] == 1

    # Case 4: Legitimate extraction into a clean small helper file still verifies as "improved"
    clean_extract_report = DiffImpactReport(
        base_ref="main",
        head_ref="feat/clean-extract",
        touched_files=[
            TouchedFileImpact(
                path="src/billing/core.py",
                hotspot=hs,
                rank=1,
                is_essential=False,
                ast_delta=_Delta(
                    path="src/billing/core.py",
                    before_max_func_cog=28,
                    after_max_func_cog=6,
                    before_cog=40,
                    after_cog=12,
                    before_sloc=120,
                    after_sloc=50,
                ),
            ),
            TouchedFileImpact(
                path="src/billing/helper.py",
                hotspot=None,
                rank=None,
                is_essential=False,
                ast_delta=_Delta(
                    path="src/billing/helper.py",
                    before_max_func_cog=None,
                    after_max_func_cog=6,
                    before_cog=None,
                    after_cog=14,
                    before_sloc=None,
                    after_sloc=45,
                ),
            ),
        ],
        missing_partners=[],
        critical_hotspot_hits=1,
        complexity_regressions=0,
    )
    out_extract = verify_diff_change(DiffPipelineResult(res, clean_extract_report, 10.0, 2))
    assert out_extract["verdict"] == "improved"
    assert out_extract["aggregate"]["net_max_func_cog_delta"] == -16
    assert out_extract["aggregate"]["net_total_cog_delta"] == -14


def test_context_pack_markdown_and_canon_modes(tmp_path: Path) -> None:
    res = _sample_analysis(tmp_path)
    md = build_context_pack(res, top=3, mode="markdown")
    assert isinstance(md, str)
    assert "Debt Context Pack" in md
    assert "src/billing/core.py" in md
    assert "Blind Hotspots" in md
    assert "Cross-Boundary Coupling" in md

    canon = build_context_pack(res, top=3, mode="canon")
    assert isinstance(canon, dict)
    assert canon["target_system"] == "canon"
    facts = canon["facts"]
    assert all(f["entity_key"].startswith("learned:debt:") for f in facts)
    assert all(f["slot_type"] in ("SINGLE_VALUED", "ACCUMULATIVE") for f in facts)


def test_mcp_server_jsonrpc_protocol_and_all_tools(tmp_path: Path) -> None:
    repo_root = str(Path(__file__).resolve().parents[1])
    server = UsuryMCPServer(cache_ttl_secs=60.0)

    # 1. initialize + ping + tools/list
    init = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert init is not None
    assert init["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION
    assert init["result"]["serverInfo"]["name"] == "usury"

    # Notification (no id) returns None
    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    listing = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = listing["result"]["tools"]
    tool_names = {t["name"] for t in tools}
    assert tool_names == {
        "usury_analyze",
        "usury_diff",
        "usury_query",
        "usury_suggest_remediation",
        "usury_context_pack",
    }
    for tool in tools:
        props = tool["inputSchema"]["properties"]
        for common_key in ("min_commits", "max_commits", "half_life_days", "include_tests", "coverage_path"):
            assert common_key in props, f"{tool['name']} missing {common_key} in inputSchema"

    # 2. Unknown method returns -32601
    bad_method = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "nope"})
    assert bad_method["error"]["code"] == -32601

    # 3. Null-byte path guard returns tool error cleanly
    bad_path = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "usury_analyze", "arguments": {"repo_path": "bad\x00path"}},
        }
    )
    assert bad_path["result"]["isError"] is True

    # 4. Real end-to-end tool calls against this repo (exercises cache reuse too)
    analyze_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "usury_analyze",
                "arguments": {"repo_path": repo_root, "focus": "hotspots", "top": 3, "min_commits": 1},
            },
        }
    )
    assert analyze_resp["result"]["isError"] is False
    parsed_analyze = json.loads(analyze_resp["result"]["content"][0]["text"])
    assert len(parsed_analyze["hotspots"]) >= 1

    query_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "usury_query",
                "arguments": {"repo_path": repo_root, "target": "calibration.py", "min_commits": 1},
            },
        }
    )
    assert query_resp["result"]["isError"] is False
    parsed_query = json.loads(query_resp["result"]["content"][0]["text"])
    assert parsed_query["matched"] >= 1

    rem_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "usury_suggest_remediation",
                "arguments": {"repo_path": repo_root, "hotspot": "#1", "min_commits": 1},
            },
        }
    )
    assert rem_resp["result"]["isError"] is False
    parsed_rem = json.loads(rem_resp["result"]["content"][0]["text"])
    assert parsed_rem["found"] is True
    assert len(parsed_rem["remediation_plan"]) >= 1

    ctx_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "usury_context_pack",
                "arguments": {"repo_path": repo_root, "top": 3, "format": "canon", "min_commits": 1},
            },
        }
    )
    assert ctx_resp["result"]["isError"] is False
    parsed_ctx = json.loads(ctx_resp["result"]["content"][0]["text"])
    assert parsed_ctx["target_system"] == "canon"
    assert len(parsed_ctx["facts"]) >= 1

    # Build a tiny self-contained 2-commit git repo for usury_diff so the test
    # never breaks on shallow CI checkouts (fetch-depth: 1 has no HEAD~1).
    mini_repo = tmp_path / "mini_repo"
    mini_repo.mkdir()
    git_env = {"GIT_TERMINAL_PROMPT": "0"}

    def _git(*args: str) -> None:
        subprocess.run(
            [
                "git",
                "-C",
                str(mini_repo),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, **git_env},
        )

    _git("init")
    (mini_repo / "app.py").write_text(
        "def process(x):\n"
        "    if x > 0:\n"
        "        for i in range(x):\n"
        "            if i % 2 == 0:\n"
        "                return i\n"
        "    return 0\n",
        encoding="utf-8",
    )
    _git("add", "app.py")
    _git("commit", "-m", "feat: initial implementation")
    (mini_repo / "app.py").write_text(
        "def process(x):\n    return 0 if x <= 0 else 0\n",
        encoding="utf-8",
    )
    _git("add", "app.py")
    _git("commit", "-m", "refactor: simplify process branching")

    # Prime the cache on mini_repo, then confirm usury_diff reuses it without re-running analysis
    mini_analyze = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "usury_analyze",
                "arguments": {"repo_path": str(mini_repo), "min_commits": 1},
            },
        }
    )
    assert mini_analyze["result"]["isError"] is False
    cache_keys_before = set(server._cache.keys())

    diff_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "usury_diff",
                "arguments": {"repo_path": str(mini_repo), "base": "HEAD~1", "head": "HEAD", "min_commits": 1},
            },
        }
    )
    assert diff_resp["result"]["isError"] is False
    assert set(server._cache.keys()) == cache_keys_before
    parsed_diff = json.loads(diff_resp["result"]["content"][0]["text"])
    assert parsed_diff["verdict"] in ("improved", "neutral", "regressed")
    assert len(parsed_diff["canon_events"]) >= 1
