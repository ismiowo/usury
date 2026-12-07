from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from usury._core import PyCouplingPair, analyze_with_backtest, diff_repo_ast
from usury.calibration import (
    CalibrationReport,
    ScoredHotspot,
    calibrate_from_backtest,
    score_hotspots,
)
from usury.config import UsuryConfig, load_config
from usury.coverage import FileCoverage, discover_coverage_file, load_coverage_file
from usury.diff import DiffImpactReport, evaluate_diff_impact
from usury.github_evidence import FilePrFriction, aggregate_pr_friction, load_github_prs


@dataclass(frozen=True)
class AnalysisOptions:
    max_commits: int = 2500
    min_commits: int = 3
    rework_days: int = 14
    half_life_days: float = 180.0
    include_tests: bool = False
    github_slug: str | None = None
    max_prs: int = 150
    use_pr_cache: bool = True
    coverage_path: Path | None = None
    auto_coverage: bool = True


@dataclass(frozen=True)
class AnalysisResult:
    repo_path: Path
    config: UsuryConfig
    total_commits: int
    elapsed_ms: float
    calibration: CalibrationReport
    hotspots: list[ScoredHotspot]
    coupling_pairs: list[PyCouplingPair]
    interface_paths: set[str]
    pr_all: dict[str, FilePrFriction] = field(default_factory=dict)
    pr_status: str | None = None
    pr_warning: str | None = None
    coverage_by_file: dict[str, FileCoverage] = field(default_factory=dict)
    coverage_source: str | None = None
    coverage_warning: str | None = None
    blind_hotspots: list[ScoredHotspot] = field(default_factory=list)


@dataclass(frozen=True)
class DiffPipelineResult:
    analysis: AnalysisResult
    diff_report: DiffImpactReport
    diff_elapsed_ms: float
    changed_count: int


def _resolve_coverage(
    repo_path: Path,
    known_paths: list[str],
    explicit_path: Path | None,
    auto_discover: bool,
) -> tuple[dict[str, FileCoverage], str | None, str | None]:
    target = explicit_path
    if target is not None and not target.is_absolute():
        if (repo_path / target).is_file():
            target = repo_path / target
    elif target is None and auto_discover:
        target = discover_coverage_file(repo_path)

    if target is None:
        return {}, None, None

    try:
        cov_map = load_coverage_file(target, repo_path=repo_path, known_paths=known_paths)
        try:
            source_label = str(target.resolve().relative_to(repo_path.resolve())).replace("\\", "/")
        except ValueError:
            source_label = target.name
        return cov_map, source_label, None
    except (OSError, ValueError) as exc:
        return {}, None, str(exc)


def run_analysis(
    repo_path: Path,
    options: AnalysisOptions | None = None,
) -> AnalysisResult:
    """
    Caso de uso puro: coordina Rust core, `.usury.toml`, evidencia opcional de PRs,
    calibracion rolling OOS (`T1->T2->T3`) y cobertura opcional de HEAD (nunca mezclada
    en T1->T2 para preservar cero data leakage temporal).
    """
    opts = options or AnalysisOptions()
    resolved = repo_path.resolve()
    cfg = load_config(resolved)

    full = analyze_with_backtest(
        str(resolved),
        max_commits=opts.max_commits,
        min_commits=opts.min_commits,
        rework_days=opts.rework_days,
        half_life_days=opts.half_life_days,
        include_tests=opts.include_tests,
    )
    snap = full.snapshot
    bt = full.backtest

    pr_all: dict[str, FilePrFriction] = {}
    pr_t2: dict[str, FilePrFriction] | None = None
    pr_t3: dict[str, FilePrFriction] | None = None
    pr_status: str | None = None
    pr_warning: str | None = None

    if opts.github_slug:
        try:
            prs, mode = load_github_prs(
                resolved,
                opts.github_slug,
                max_prs=opts.max_prs,
                use_cache=opts.use_pr_cache,
            )
            pr_all = aggregate_pr_friction(prs)
            eval_cut = int(getattr(bt, "eval_split_ts", 0) or 0)
            pr_t2 = aggregate_pr_friction(
                prs,
                after_ts=bt.split_ts,
                before_ts=eval_cut if eval_cut > 0 else None,
            )
            pr_t3 = aggregate_pr_friction(prs, after_ts=eval_cut) if eval_cut > 0 else None
            cal_preview_matched = sum(1 for r in bt.rows if r.t1.path in pr_t2)
            extra = (
                " (sin GITHUB_TOKEN: limitado a 15 PRs por REST)"
                if mode == "rest-no-token"
                else ""
            )
            pr_status = (
                f"{len(prs)} PRs ({mode}) | {cal_preview_matched} archivos con PRs en T2{extra}"
            )
        except (RuntimeError, ValueError, OSError) as exc:
            pr_warning = str(exc)

    cal = calibrate_from_backtest(
        bt,
        t2_pr_friction=pr_t2,
        t3_pr_friction=pr_t3,
        config=cfg,
    )
    filtered_files = [f for f in snap.files if not cfg.is_ignored(f.path)]
    ranked = score_hotspots(filtered_files, cal.weights, config=cfg)
    interface_paths = {item.snapshot.path for item in ranked if item.is_interface}
    filtered_pairs = [
        p
        for p in snap.coupling_pairs
        if not cfg.is_ignored(p.file_a) and not cfg.is_ignored(p.file_b)
    ]

    cov_map, cov_source, cov_warning = _resolve_coverage(
        resolved,
        known_paths=[item.snapshot.path for item in ranked],
        explicit_path=opts.coverage_path,
        auto_discover=opts.auto_coverage,
    )

    blind = [
        item
        for item in ranked
        if not item.is_interface
        and not cfg.is_essential(item.snapshot.path)
        and item.score >= cfg.hotspot_score_threshold
        and item.snapshot.path in cov_map
        and cov_map[item.snapshot.path].line_rate < cfg.low_coverage_threshold
    ]

    return AnalysisResult(
        repo_path=resolved,
        config=cfg,
        total_commits=snap.total_commits,
        elapsed_ms=full.elapsed_ms,
        calibration=cal,
        hotspots=ranked,
        coupling_pairs=filtered_pairs,
        interface_paths=interface_paths,
        pr_all=pr_all,
        pr_status=pr_status,
        pr_warning=pr_warning,
        coverage_by_file=cov_map,
        coverage_source=cov_source,
        coverage_warning=cov_warning,
        blind_hotspots=blind,
    )


def run_diff(
    repo_path: Path,
    base_ref: str,
    head_ref: str | None = None,
    options: AnalysisOptions | None = None,
    analysis: AnalysisResult | None = None,
) -> DiffPipelineResult:
    """Ejecuta el pipeline de analisis + delta AST del diff y evalua impacto de PR."""
    opts = options or AnalysisOptions()
    resolved_analysis = analysis if analysis is not None else run_analysis(repo_path, options=opts)
    diff_res = diff_repo_ast(
        str(resolved_analysis.repo_path),
        base_ref,
        head_ref,
        include_tests=opts.include_tests,
    )

    # Si hubo archivos nuevos en el diff que no estaban en el snapshot, alineamos cobertura tambien para ellos
    cov_map = resolved_analysis.coverage_by_file
    if opts.coverage_path is not None or (
        opts.auto_coverage and resolved_analysis.coverage_source is not None
    ):
        all_paths = list(
            {*(item.snapshot.path for item in resolved_analysis.hotspots), *diff_res.changed_files}
        )
        cov_map, _, _ = _resolve_coverage(
            resolved_analysis.repo_path,
            known_paths=all_paths,
            explicit_path=opts.coverage_path,
            auto_discover=opts.auto_coverage,
        )

    diff_report = evaluate_diff_impact(
        base_ref=base_ref,
        head_ref=head_ref,
        changed_files=diff_res.changed_files,
        ast_deltas=diff_res.ast_deltas,
        ranked_hotspots=resolved_analysis.hotspots,
        coupling_pairs=resolved_analysis.coupling_pairs,
        config=resolved_analysis.config,
        coverage_by_file=cov_map,
    )
    return DiffPipelineResult(
        analysis=resolved_analysis,
        diff_report=diff_report,
        diff_elapsed_ms=diff_res.elapsed_ms,
        changed_count=len(diff_res.changed_files),
    )
