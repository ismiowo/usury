from __future__ import annotations

import json
import re
from typing import Literal

from usury import __version__
from usury.calibration import PILLAR_NAMES, ScoredHotspot, effective_weights_for_role
from usury.diff import classify_coupling_kind
from usury.pipeline import AnalysisResult, DiffPipelineResult
from usury.report_html import _recommended_action

FocusMode = Literal["all", "hotspots", "coupling", "rework"]

_KEY_SAFE_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _canon_key_segment(path: str) -> str:
    cleaned = path.strip().replace("\\", "/").replace("/", "__")
    cleaned = _KEY_SAFE_RE.sub("_", cleaned).strip("_")
    return cleaned[:96] or "unknown"


def _partners_map(res: AnalysisResult) -> dict[str, list[dict[str, object]]]:
    partners_by_file: dict[str, list[dict[str, object]]] = {}
    for pair in res.coupling_pairs:
        is_cross = bool(getattr(pair, "cross_boundary", False))
        kind = classify_coupling_kind(pair.file_a, pair.file_b, res.interface_paths)
        partners_by_file.setdefault(pair.file_a, []).append(
            {
                "partner": pair.file_b,
                "co_changes": pair.co_changes,
                "confidence": round(pair.confidence_a_to_b, 4),
                "cross_boundary": is_cross,
                "kind": kind,
            }
        )
        partners_by_file.setdefault(pair.file_b, []).append(
            {
                "partner": pair.file_a,
                "co_changes": pair.co_changes,
                "confidence": round(pair.confidence_b_to_a, 4),
                "cross_boundary": is_cross,
                "kind": kind,
            }
        )
    for plist in partners_by_file.values():
        plist.sort(
            key=lambda x: float(x["confidence"]) * int(x["co_changes"]),
            reverse=True,
        )
    return partners_by_file


def _serialize_calibration(res: AnalysisResult) -> dict[str, object]:
    cal = res.calibration
    b = cal.baselines
    caveats = [
        "Bug fixes are inferred from commit-message keywords (fix/bug/revert/regression), not SZZ root-cause tracing.",
    ]
    if cal.social_note:
        caveats.append(cal.social_note)
    if res.coverage_by_file:
        caveats.append(
            "HEAD line coverage is applied as an actionability overlay only and excluded from T1->T2->T3 calibration."
        )

    return {
        "validation_mode": cal.validation_mode,
        "confidence": cal.confidence,
        "confidence_reason": cal.confidence_reason,
        "sample_size_fit": cal.sample_size,
        "sample_size_eval": cal.eval_sample_size,
        "held_out_fixes": cal.t2_total_fixes,
        "shrinkage_lambda": round(cal.shrinkage_lambda, 4),
        "backtest_rho": round(cal.backtest_rho, 4),
        "rho_ci_95": [round(cal.rho_ci_low, 4), round(cal.rho_ci_high, 4)],
        "top20_capture": round(cal.top20_bug_capture, 4),
        "capture_ci_95": [round(cal.capture_ci_low, 4), round(cal.capture_ci_high, 4)],
        "lift_vs_random": round(cal.lift_vs_random, 2),
        "baselines": {
            "usury": round(b.usury_capture, 4),
            "fixed_prior": round(b.fixed_prior_capture, 4),
            "churn_only": round(b.churn_only_capture, 4),
            "static_ast": round(b.static_ast_capture, 4),
            "loc_only": round(b.loc_only_capture, 4),
            "random": round(b.random_capture, 4),
        },
        "weights": {p: round(cal.weights[p], 4) for p in PILLAR_NAMES},
        "pillar_rhos": {p: round(cal.pillar_rhos[p], 4) for p in PILLAR_NAMES},
        "windows": {
            "t1_commits": cal.t1_commits,
            "t2_commits": cal.t2_commits,
            "t3_commits": cal.t3_commits,
        },
        "pr_enriched": cal.pr_enriched,
        "caveats": caveats,
    }


def _serialize_hotspot(
    rank: int,
    item: ScoredHotspot,
    res: AnalysisResult,
    partners_by_file: dict[str, list[dict[str, object]]],
) -> dict[str, object]:
    f = item.snapshot
    eff_w = item.effective_weights or effective_weights_for_role(
        res.calibration.weights, item.is_interface
    )
    p_list = partners_by_file.get(f.path, [])
    top_p = (
        (
            str(p_list[0]["partner"]),
            float(p_list[0]["confidence"]) * 100.0,
            int(p_list[0]["co_changes"]),
            bool(p_list[0]["cross_boundary"]),
        )
        if p_list
        else None
    )
    fcov = res.coverage_by_file.get(f.path)
    cov_rate = fcov.line_rate if fcov is not None else None
    is_essential = res.config.is_essential(f.path)
    is_blind = bool(
        cov_rate is not None
        and not item.is_interface
        and not is_essential
        and item.score >= res.config.hotspot_score_threshold
        and cov_rate < res.config.low_coverage_threshold
    )
    diagnosis, action = _recommended_action(
        item,
        top_p,
        cov_pct=cov_rate,
        low_cov_threshold=res.config.low_coverage_threshold,
    )
    contributions = {
        p: round(eff_w[p] * item.pillar_percentiles[p] * 100.0, 2) for p in PILLAR_NAMES
    }

    return {
        "rank": rank,
        "path": f.path,
        "language": f.language,
        "role": "interface" if item.is_interface else "src",
        "score": round(item.score * 100.0, 2),
        "essential": is_essential,
        "blind_hotspot": is_blind,
        "coverage": round(cov_rate * 100.0, 1) if cov_rate is not None else None,
        "dominant_pillar": item.dominant_pillar,
        "diagnosis": diagnosis,
        "recommended_action": action,
        "pillars": {p: round(item.pillar_percentiles[p] * 100.0, 2) for p in PILLAR_NAMES},
        "effective_weights": {p: round(eff_w[p], 4) for p in PILLAR_NAMES},
        "contributions": contributions,
        "metrics": {
            "commits": f.commits,
            "churn_lines": f.churn_lines,
            "authors": f.authors,
            "fix_commits": f.fix_commits,
            "fix_ratio": round(f.fix_ratio, 4),
            "early_rework_rate": round(f.early_rework_rate, 4),
            "early_rework_lines": f.early_rework_lines,
            "sloc": f.sloc,
            "cognitive_complexity": f.cognitive_complexity,
            "max_func_cognitive": f.max_func_cognitive,
            "worst_func_name": getattr(f, "worst_func_name", ""),
            "worst_func_line": getattr(f, "worst_func_line", 0),
            "max_nesting": f.max_nesting,
            "max_func_lines": f.max_func_lines,
            "func_count": f.func_count,
            "in_coupled_partners": f.in_coupled_partners,
            "out_coupled_partners": f.out_coupled_partners,
            "coupling_cochanges": f.coupling_cochanges,
            "cross_boundary_cochanges": getattr(f, "cross_boundary_cochanges", 0),
        },
        "partners": p_list[:6],
    }


def serialize_analysis_agent(
    res: AnalysisResult,
    top: int = 10,
    focus: FocusMode = "all",
) -> dict[str, object]:
    """Emits clean, deterministic JSON payload tailored for AI coding agents."""
    partners_by_file = _partners_map(res)
    rank_by_path = {item.snapshot.path: idx for idx, item in enumerate(res.hotspots, start=1)}

    ordered = list(res.hotspots)
    if focus == "rework":
        ordered.sort(
            key=lambda it: (it.snapshot.early_rework_lines, it.snapshot.early_rework_rate, it.score),
            reverse=True,
        )
    elif focus == "coupling":
        ordered.sort(
            key=lambda it: (
                getattr(it.snapshot, "cross_boundary_cochanges", 0),
                it.snapshot.coupling_cochanges,
                it.score,
            ),
            reverse=True,
        )

    selected_hotspots = [
        _serialize_hotspot(rank_by_path[item.snapshot.path], item, res, partners_by_file)
        for item in ordered[: max(1, top)]
    ]

    pairs_limit = max(top, 12) if focus in ("all", "coupling") else 6
    pairs_out = [
        {
            "file_a": p.file_a,
            "file_b": p.file_b,
            "co_changes": p.co_changes,
            "p_b_given_a": round(p.confidence_a_to_b, 4),
            "p_a_given_b": round(p.confidence_b_to_a, 4),
            "cross_boundary": bool(getattr(p, "cross_boundary", False)),
            "kind": classify_coupling_kind(p.file_a, p.file_b, res.interface_paths),
        }
        for p in res.coupling_pairs[:pairs_limit]
    ]

    return {
        "schema_version": "1.0",
        "tool": "usury",
        "version": __version__,
        "repo": res.repo_path.name,
        "repo_path": str(res.repo_path),
        "focus": focus,
        "total_commits": res.total_commits,
        "total_modules": len(res.hotspots),
        "elapsed_ms": round(res.elapsed_ms, 1),
        "calibration": _serialize_calibration(res),
        "coverage": {
            "loaded": bool(res.coverage_by_file),
            "source": res.coverage_source,
            "matched_files": len(res.coverage_by_file),
            "blind_hotspot_count": len(res.blind_hotspots),
            "low_coverage_threshold": res.config.low_coverage_threshold,
        },
        "hotspots": selected_hotspots,
        "coupling_pairs": pairs_out,
    }


def format_analysis_jsonl(payload: dict[str, object]) -> str:
    """Emits newline-delimited JSON events for streaming agent pipelines."""
    events: list[dict[str, object]] = [
        {
            "type": "calibration",
            "repo": payload["repo"],
            "version": payload["version"],
            "total_commits": payload["total_commits"],
            "total_modules": payload["total_modules"],
            "calibration": payload["calibration"],
            "coverage": payload["coverage"],
        }
    ]
    for hs in payload.get("hotspots", []):
        if isinstance(hs, dict):
            events.append({"type": "hotspot", **hs})
    for pair in payload.get("coupling_pairs", []):
        if isinstance(pair, dict):
            events.append({"type": "coupling", **pair})
    return "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events)


def query_target(res: AnalysisResult, target: str) -> dict[str, object]:
    """
    Looks up exact 4-pillar score math, historical metrics, coupling partners, and
    coverage for a file path (exact or suffix match) or function name.
    """
    q = target.strip().replace("\\", "/")
    partners_by_file = _partners_map(res)
    rank_by_path = {item.snapshot.path: idx for idx, item in enumerate(res.hotspots, start=1)}

    matches: list[ScoredHotspot] = []
    for item in res.hotspots:
        if item.snapshot.path == q:
            matches = [item]
            break
    if not matches:
        q_low = q.lower()
        for item in res.hotspots:
            p = item.snapshot.path.lower()
            fn = getattr(item.snapshot, "worst_func_name", "").lower()
            if p.endswith(("/" + q_low, q_low)) or (fn and fn == q_low):
                matches.append(item)
    if not matches:
        q_low = q.lower()
        for item in res.hotspots:
            p = item.snapshot.path.lower()
            fn = getattr(item.snapshot, "worst_func_name", "").lower()
            if q_low in p or (fn and q_low in fn):
                matches.append(item)

    serialized = [
        _serialize_hotspot(rank_by_path[item.snapshot.path], item, res, partners_by_file)
        for item in matches[:5]
    ]
    return {
        "schema_version": "1.0",
        "repo": res.repo_path.name,
        "query": target,
        "matched": len(matches),
        "calibration_confidence": res.calibration.confidence,
        "calibration_rho": round(res.calibration.backtest_rho, 4),
        "results": serialized,
    }


def suggest_remediation(res: AnalysisResult, hotspot: str) -> dict[str, object]:
    """
    Generates ranked, evidence-backed remediation steps for a hotspot identified by
    rank (`"1"`, `"#1"`) or file path.
    """
    key = hotspot.strip().lstrip("#")
    target_item: ScoredHotspot | None = None
    target_rank = 0

    if key.isdigit():
        idx = int(key) - 1
        if 0 <= idx < len(res.hotspots):
            target_item = res.hotspots[idx]
            target_rank = idx + 1
    else:
        q = key.replace("\\", "/")
        for idx, item in enumerate(res.hotspots, start=1):
            if item.snapshot.path == q or item.snapshot.path.endswith("/" + q):
                target_item = item
                target_rank = idx
                break

    if target_item is None:
        return {
            "schema_version": "1.0",
            "found": False,
            "query": hotspot,
            "error": f"Hotspot '{hotspot}' not found in analyzed modules.",
        }

    partners_by_file = _partners_map(res)
    hs_data = _serialize_hotspot(target_rank, target_item, res, partners_by_file)
    f = target_item.snapshot
    fn_name = getattr(f, "worst_func_name", "")
    fn_line = getattr(f, "worst_func_line", 0)
    fn_ref = f"{fn_name}:{fn_line}" if fn_name and fn_line else f.path
    fcov = res.coverage_by_file.get(f.path)
    cov_pct = (fcov.line_rate * 100.0) if fcov is not None else None
    partners = partners_by_file.get(f.path, [])

    steps: list[dict[str, object]] = []

    if (
        cov_pct is not None
        and cov_pct < res.config.low_coverage_threshold * 100.0
        and not target_item.is_interface
    ):
        steps.append(
            {
                "priority": len(steps) + 1,
                "category": "characterization_tests",
                "action": f"Add characterization tests around {fn_ref} before changing structure.",
                "evidence": (
                    f"Line coverage is {cov_pct:.1f}% (< {res.config.low_coverage_threshold*100:.0f}% threshold) "
                    f"on a score-{hs_data['score']} hotspot with {f.fix_commits} historical fixes."
                ),
                "verify_with": f"Re-run coverage and verify {f.path} rises above {res.config.low_coverage_threshold*100:.0f}% before refactoring.",
            }
        )

    if target_item.is_interface:
        cross_partners = [p for p in partners if p["cross_boundary"]]
        p_names = ", ".join(str(p["partner"]) for p in (cross_partners or partners)[:3])
        steps.append(
            {
                "priority": len(steps) + 1,
                "category": "stabilize_contract",
                "action": f"Split or version public contract {f.path} by domain boundary.",
                "evidence": (
                    f"Interface touched in {f.commits} commits with {f.coupling_cochanges} co-changes"
                    + (f" (top coupled implementations: {p_names})." if p_names else ".")
                ),
                "verify_with": "Run `usury diff` after splitting to confirm reduced cross-boundary coupling and no forgotten callers.",
            }
        )
    elif f.max_func_cognitive >= 15 or f.max_nesting >= 4:
        steps.append(
            {
                "priority": len(steps) + 1,
                "category": "reduce_complexity_peak",
                "action": f"Decompose {fn_ref} into flat, single-purpose helpers.",
                "evidence": (
                    f"Peak function cognitive complexity = {f.max_func_cognitive} "
                    f"(length {f.max_func_lines}L, max nesting depth {f.max_nesting})."
                ),
                "verify_with": f"Run `usury diff` and verify `max_func_cog_delta < 0` on {f.path}.",
            }
        )

    cross_partners = [p for p in partners if p["cross_boundary"]]
    if cross_partners:
        top_cp = cross_partners[0]
        steps.append(
            {
                "priority": len(steps) + 1,
                "category": "decouple_boundary",
                "action": f"Narrow the cross-boundary dependency between {f.path} and {top_cp['partner']}.",
                "evidence": (
                    f"Co-changed {top_cp['co_changes']}x across directory boundary "
                    f"({float(top_cp['confidence'])*100:.0f}% conditional probability)."
                ),
                "verify_with": f"Check `usury diff` when editing {f.path} to ensure {top_cp['partner']} is updated or decoupled.",
            }
        )

    if f.early_rework_rate >= 0.10:
        steps.append(
            {
                "priority": len(steps) + 1,
                "category": "contain_rework",
                "action": f"Isolate volatile logic in {f.path} behind a stable seam.",
                "evidence": (
                    f"Exact hunk-level early rework (<=14d) is {f.early_rework_rate*100:.1f}% "
                    f"({f.early_rework_lines} rewritten lines)."
                ),
                "verify_with": "Track 14-day rework rate over upcoming PRs.",
            }
        )

    if f.authors >= 8 and not res.calibration.social_disabled:
        steps.append(
            {
                "priority": len(steps) + 1,
                "category": "reduce_coordination_friction",
                "action": f"Partition {f.path} along feature/domain seams so parallel PRs stop colliding.",
                "evidence": f"{f.authors} distinct authors touched this file across {f.commits} commits.",
                "verify_with": "Check author fan-in per split module after decomposition.",
            }
        )

    if not steps:
        steps.append(
            {
                "priority": 1,
                "category": "targeted_cleanup",
                "action": str(hs_data["recommended_action"]),
                "evidence": f"Score {hs_data['score']}/100 driven by {target_item.dominant_pillar}.",
                "verify_with": "Run `usury diff` after changes to confirm no complexity or coupling regressions.",
            }
        )

    return {
        "schema_version": "1.0",
        "found": True,
        "repo": res.repo_path.name,
        "hotspot": hs_data,
        "calibration_confidence": res.calibration.confidence,
        "remediation_plan": steps,
    }


def verify_diff_change(pipe: DiffPipelineResult) -> dict[str, object]:
    """
    Closed-loop verification sensor: compares before/after AST complexity, nesting,
    blind-hotspot exposure, contract changes, and missing co-change partners on a diff,
    returning a deterministic verdict plus Canon-compatible event payloads.
    """
    report = pipe.diff_report
    cal = pipe.analysis.calibration
    deltas_out: list[dict[str, object]] = []

    net_max_cog = 0
    net_total_cog = 0
    net_sloc = 0
    improvements = 0
    new_file_regressions = 0
    new_file_cog_threshold = 15

    for t in report.touched_files:
        d = t.ast_delta
        max_cog_delta = t.max_func_cog_delta
        total_cog_delta = (
            (d.after_cog - d.before_cog)
            if (d is not None and d.before_cog is not None and d.after_cog is not None)
            else None
        )
        nesting_delta = (
            (d.after_max_nesting - d.before_max_nesting)
            if (
                d is not None
                and d.before_max_nesting is not None
                and d.after_max_nesting is not None
            )
            else None
        )
        sloc_delta = t.sloc_delta

        is_new_file = (
            d is not None
            and d.before_max_func_cog is None
            and d.after_max_func_cog is not None
        )
        is_deleted_file = (
            d is not None
            and d.before_max_func_cog is not None
            and d.after_max_func_cog is None
        )

        # Count complexity added in newly created non-interface files so moving a messy
        # function out of a hotspot into a brand-new file can't game the verdict as "improved".
        if is_new_file and d is not None:
            if not t.is_interface:
                max_cog_delta = d.after_max_func_cog
                total_cog_delta = d.after_cog
                if d.after_sloc is not None:
                    sloc_delta = d.after_sloc
                if (d.after_max_func_cog or 0) >= new_file_cog_threshold:
                    new_file_regressions += 1
            status = "new"
        elif is_deleted_file and d is not None:
            if not t.is_interface:
                max_cog_delta = -(d.before_max_func_cog or 0)
                total_cog_delta = -(d.before_cog or 0) if d.before_cog is not None else None
                if d.before_sloc is not None:
                    sloc_delta = -d.before_sloc
            status = "deleted"
        elif (max_cog_delta is not None and max_cog_delta > 0) or (
            total_cog_delta is not None and total_cog_delta > 0 and (max_cog_delta or 0) >= 0
        ):
            status = "regressed"
        elif (max_cog_delta is not None and max_cog_delta < 0) or (
            total_cog_delta is not None and total_cog_delta < 0
        ):
            status = "improved"
            improvements += 1
        else:
            status = "neutral"

        if max_cog_delta is not None:
            net_max_cog += max_cog_delta
        if total_cog_delta is not None:
            net_total_cog += total_cog_delta
        if sloc_delta is not None:
            net_sloc += sloc_delta

        deltas_out.append(
            {
                "path": t.path,
                "role": "interface" if t.is_interface else "src",
                "status": status,
                "hotspot_score": round(t.hotspot.score * 100.0, 2) if t.hotspot else None,
                "rank": t.rank,
                "essential": t.is_essential,
                "coverage": round(t.coverage * 100.0, 1) if t.coverage is not None else None,
                "blind_hotspot": t.is_blind_hotspot,
                "before_max_func_cog": d.before_max_func_cog if d else None,
                "after_max_func_cog": d.after_max_func_cog if d else None,
                "max_func_cog_delta": max_cog_delta,
                "total_cog_delta": total_cog_delta,
                "nesting_delta": nesting_delta,
                "sloc_delta": sloc_delta,
                "after_worst_func": (
                    f"{d.after_worst_func_name}:{d.after_worst_func_line}"
                    if (d and d.after_worst_func_name and d.after_worst_func_line)
                    else None
                ),
            }
        )

    missing_out = [
        {
            "changed_file": m.changed_file,
            "missing_partner": m.missing_partner,
            "confidence": round(m.confidence, 4),
            "co_changes": m.co_changes,
            "changed_is_interface": m.changed_is_interface,
            "partner_is_interface": m.partner_is_interface,
        }
        for m in report.missing_partners[:10]
    ]

    effective_regressions = report.complexity_regressions + new_file_regressions
    has_regression = effective_regressions > 0 or bool(report.missing_partners)
    net_improved = (net_max_cog < 0) or (net_max_cog <= 0 and net_total_cog < 0)
    if has_regression and (improvements == 0 or not net_improved):
        verdict = "regressed"
    elif (
        improvements > 0
        and not report.missing_partners
        and net_improved
        and (effective_regressions == 0 or net_max_cog < 0)
    ):
        verdict = "improved"
    elif improvements > 0 and (net_max_cog > 0 or net_total_cog > 0):
        verdict = "regressed"
    else:
        verdict = "neutral"

    ref_label = (
        f"{report.base_ref}..{report.head_ref}"
        if report.head_ref
        else f"{report.base_ref}..WORKTREE"
    )
    summary = (
        f"Verdict {verdict.upper()} on {ref_label}: "
        f"net max_fn_cog {net_max_cog:+d}, net total_cog {net_total_cog:+d}, "
        f"{effective_regressions} complexity regressions, "
        f"{improvements} improvements, {len(report.missing_partners)} missing co-change partners."
    )

    # Emit Canon-compatible assertion payloads using `learned:debt:*` (fits Canon's default
    # `canon_policy.yaml` `"learned:*": "soft_lww"` rule cleanly without bypassing Canon HMAC).
    canon_events: list[dict[str, object]] = [
        {
            "tool": "canon_assert_fact",
            "entity_key": f"learned:debt:last_verify:{_canon_key_segment(pipe.analysis.repo_path.name)}",
            "slot_type": "SINGLE_VALUED",
            "value": summary,
            "suggested_authority": "CODE_VERIFIED",
            "evidence": {
                "verdict": verdict,
                "ref": ref_label,
                "net_max_func_cog_delta": net_max_cog,
                "missing_partners": len(report.missing_partners),
            },
        }
    ]
    for item in deltas_out[:5]:
        if item["status"] in ("improved", "regressed"):
            canon_events.append(
                {
                    "tool": "canon_assert_fact",
                    "entity_key": f"learned:debt:module:{_canon_key_segment(str(item['path']))}",
                    "slot_type": "SINGLE_VALUED",
                    "value": (
                        f"{item['path']}: {item['status']} in {ref_label} "
                        f"(max_fn_cog {item['before_max_func_cog']}->{item['after_max_func_cog']}, "
                        f"score={item['hotspot_score']}, cov={item['coverage']})"
                    ),
                    "suggested_authority": "CODE_VERIFIED",
                }
            )

    return {
        "schema_version": "1.0",
        "tool": "usury",
        "version": __version__,
        "repo": pipe.analysis.repo_path.name,
        "base_ref": report.base_ref,
        "head_ref": report.head_ref,
        "verdict": verdict,
        "summary": summary,
        "aggregate": {
            "changed_files": pipe.changed_count,
            "tracked_touched_files": len(report.touched_files),
            "net_max_func_cog_delta": net_max_cog,
            "net_total_cog_delta": net_total_cog,
            "net_sloc_delta": net_sloc,
            "complexity_regressions": effective_regressions,
            "complexity_improvements": improvements,
            "critical_hotspot_hits": report.critical_hotspot_hits,
            "blind_hotspot_hits": report.blind_hotspot_hits,
            "contract_changes": report.contract_changes,
            "missing_partner_count": len(report.missing_partners),
        },
        "calibration_trust": {
            "validation_mode": cal.validation_mode,
            "confidence": cal.confidence,
            "backtest_rho": round(cal.backtest_rho, 4),
            "rho_ci_95": [round(cal.rho_ci_low, 4), round(cal.rho_ci_high, 4)],
            "top20_capture": round(cal.top20_bug_capture, 4),
            "capture_ci_95": [round(cal.capture_ci_low, 4), round(cal.capture_ci_high, 4)],
        },
        "touched_files": deltas_out,
        "missing_partners": missing_out,
        "canon_events": canon_events,
    }


def format_diff_jsonl(payload: dict[str, object]) -> str:
    events: list[dict[str, object]] = [
        {
            "type": "verdict",
            "repo": payload["repo"],
            "base_ref": payload["base_ref"],
            "head_ref": payload["head_ref"],
            "verdict": payload["verdict"],
            "summary": payload["summary"],
            "aggregate": payload["aggregate"],
            "calibration_trust": payload["calibration_trust"],
        }
    ]
    for item in payload.get("touched_files", []):
        if isinstance(item, dict):
            events.append({"type": "touched_file", **item})
    for m in payload.get("missing_partners", []):
        if isinstance(m, dict):
            events.append({"type": "missing_partner", **m})
    for ev in payload.get("canon_events", []):
        if isinstance(ev, dict):
            events.append({"type": "canon_event", **ev})
    return "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events)


def build_context_pack(
    res: AnalysisResult,
    top: int = 5,
    mode: Literal["markdown", "canon"] = "markdown",
) -> str | dict[str, object]:
    """
    Produces a compact, token-efficient Debt Context Pack suitable for agent system prompts
    (mode="markdown") or direct ingestion into Canon via `canon_assert_fact` (mode="canon").
    """
    cal = res.calibration
    partners_by_file = _partners_map(res)
    top_items = res.hotspots[: max(1, top)]

    if mode == "canon":
        facts: list[dict[str, object]] = [
            {
                "entity_key": "learned:debt:calibration_summary",
                "slot_type": "SINGLE_VALUED",
                "value": (
                    f"Usury {cal.validation_mode} ({cal.confidence.upper()} confidence): "
                    f"rho={cal.backtest_rho:+.2f} [95% CI {cal.rho_ci_low:+.2f}..{cal.rho_ci_high:+.2f}], "
                    f"top20 capture={cal.top20_bug_capture*100:.1f}% ({cal.lift_vs_random:.1f}x vs 20% random)."
                ),
                "suggested_authority": "REPO_ORACLE",
            }
        ]
        for rank, item in enumerate(top_items, start=1):
            f = item.snapshot
            fn_name = getattr(f, "worst_func_name", "")
            fn_line = getattr(f, "worst_func_line", 0)
            fn_tag = (
                f" worst_fn={fn_name}:{fn_line} (cog={f.max_func_cognitive})"
                if fn_name and fn_line
                else ""
            )
            fcov = res.coverage_by_file.get(f.path)
            cov_tag = f" cov={fcov.line_rate*100:.0f}%" if fcov is not None else ""
            facts.append(
                {
                    "entity_key": f"learned:debt:hotspot_{rank}",
                    "slot_type": "SINGLE_VALUED",
                    "value": (
                        f"#{rank} {f.path} (score={item.score*100:.0f}, driver={item.dominant_pillar}, "
                        f"fixes={f.fix_commits}/{f.commits}, rework={f.early_rework_rate*100:.0f}%{fn_tag}{cov_tag})"
                    ),
                    "suggested_authority": "REPO_ORACLE",
                }
            )
        cross_pairs = [p for p in res.coupling_pairs if getattr(p, "cross_boundary", False)][:5]
        for pair in cross_pairs:
            conf = max(pair.confidence_a_to_b, pair.confidence_b_to_a) * 100.0
            facts.append(
                {
                    "entity_key": f"learned:debt:coupling:{_canon_key_segment(pair.file_a)}",
                    "slot_type": "ACCUMULATIVE",
                    "value": (
                        f"Cross-boundary co-change: {pair.file_a} <-> {pair.file_b} "
                        f"({conf:.0f}% conditional prob, {pair.co_changes}x)"
                    ),
                    "suggested_authority": "REPO_ORACLE",
                }
            )
        return {
            "schema_version": "1.0",
            "target_system": "canon",
            "repo": res.repo_path.name,
            "context_path": str(res.repo_path),
            "canon_policy_hint": '"learned:*": "soft_lww" (already enabled in Canon default canon_policy.yaml)',
            "facts": facts,
        }

    lines = [
        f"# Usury Debt Context Pack // {res.repo_path.name}",
        (
            f"- Audit: {cal.validation_mode}, confidence={cal.confidence.upper()}, "
            f"OOS rho={cal.backtest_rho:+.2f} (95% CI {cal.rho_ci_low:+.2f}..{cal.rho_ci_high:+.2f}), "
            f"top-20% capture={cal.top20_bug_capture*100:.1f}% ({cal.lift_vs_random:.1f}x vs 20% random; "
            f"static AST={cal.baselines.static_ast_capture*100:.1f}%, churn={cal.baselines.churn_only_capture*100:.1f}%)."
        ),
        "- Caveat: bug-fix counts come from commit-message keywords, not SZZ root-cause tracing.",
        "",
        "## Priority Hotspots (treat with extra care)",
    ]
    for rank, item in enumerate(top_items, start=1):
        f = item.snapshot
        fn_name = getattr(f, "worst_func_name", "")
        fn_line = getattr(f, "worst_func_line", 0)
        loc_hint = (
            f", worst={fn_name}:{fn_line} cog={f.max_func_cognitive}"
            if fn_name and fn_line
            else ""
        )
        fcov = res.coverage_by_file.get(f.path)
        cov_hint = f", cov={fcov.line_rate*100:.0f}%" if fcov is not None else ""
        role_tag = " [interface]" if item.is_interface else ""
        plist = partners_by_file.get(f.path, [])
        partner_hint = (
            f", co-changes with {plist[0]['partner']} ({float(plist[0]['confidence'])*100:.0f}%)"
            if plist
            else ""
        )
        lines.append(
            f"{rank}. `{f.path}`{role_tag} -- score {item.score*100:.0f}/100 ({item.dominant_pillar}, "
            f"{f.fix_commits} fixes/{f.commits} commits, {f.early_rework_rate*100:.0f}% rework{loc_hint}{cov_hint}{partner_hint})"
        )

    if res.blind_hotspots:
        lines.append("")
        lines.append("## Blind Hotspots (high risk + low test coverage -- add tests first)")
        for item in res.blind_hotspots[:5]:
            fcov = res.coverage_by_file[item.snapshot.path]
            lines.append(
                f"- `{item.snapshot.path}`: score {item.score*100:.0f}/100, line coverage {fcov.line_rate*100:.0f}%"
            )

    cross_pairs = [p for p in res.coupling_pairs if getattr(p, "cross_boundary", False)][:5]
    if cross_pairs:
        lines.append("")
        lines.append("## Cross-Boundary Coupling Hazards (check partners on every edit)")
        for pair in cross_pairs:
            conf = max(pair.confidence_a_to_b, pair.confidence_b_to_a) * 100.0
            lines.append(
                f"- `{pair.file_a}` <-> `{pair.file_b}` ({conf:.0f}% conditional co-change, {pair.co_changes}x)"
            )

    return "\n".join(lines)
