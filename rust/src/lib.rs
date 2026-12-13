pub mod ast;
pub mod git;

#[cfg(feature = "python")]
mod py_bindings {
    use std::path::Path;
    use std::time::Instant;

    use pyo3::exceptions::PyRuntimeError;
    use pyo3::prelude::*;

    use crate::ast::{extract_ast_at_commit, extract_ast_files, is_supported_source, FileAstSignals};
    use crate::git::metrics::{aggregate_git_signals, compute_top_author_share};
    use crate::git::parser::{
        list_changed_files_with_renames, load_git_commits, map_head_paths_to_past,
    };
    use crate::git::{is_test_or_noise, CouplingPair, FileGitSignals};

    #[pyclass(get_all)]
    #[derive(Clone)]
    pub struct PyFileSnapshot {
        pub path: String,
        pub language: String,
        pub commits: usize,
        pub churn_lines: usize,
        pub decayed_commits: f64,
        pub decayed_churn: f64,
        pub decayed_fixes: f64,
        pub decayed_cochanges: f64,
        pub authors: usize,
        pub fix_commits: usize,
        pub fix_ratio: f64,
        pub early_rework_rate: f64,
        pub early_rework_lines: usize,
        pub out_coupled_partners: usize,
        pub in_coupled_partners: usize,
        pub coupling_cochanges: usize,
        pub cross_boundary_cochanges: usize,
        pub coupling_max_in_conf: f64,
        pub sloc: usize,
        pub cognitive_complexity: usize,
        pub max_func_cognitive: usize,
        pub worst_func_name: String,
        pub worst_func_line: usize,
        pub cog_density: f64,
        pub max_nesting: usize,
        pub max_func_lines: usize,
        pub func_count: usize,
        pub satd_count: usize,
        pub contract_decl_count: usize,
        pub is_interface: bool,
    }

    impl PyFileSnapshot {
        fn from_parts(g: &FileGitSignals, a: &FileAstSignals) -> Self {
            Self {
                path: g.path.clone(),
                language: a.language.clone(),
                commits: g.commits,
                churn_lines: g.churn_lines,
                decayed_commits: g.decayed_commits,
                decayed_churn: g.decayed_churn,
                decayed_fixes: g.decayed_fixes,
                decayed_cochanges: g.decayed_cochanges,
                authors: g.authors,
                fix_commits: g.fix_commits,
                fix_ratio: g.fix_ratio,
                early_rework_rate: g.early_rework_rate,
                early_rework_lines: g.early_rework_lines,
                out_coupled_partners: g.out_coupled_partners,
                in_coupled_partners: g.in_coupled_partners,
                coupling_cochanges: g.coupling_cochanges,
                cross_boundary_cochanges: g.cross_boundary_cochanges,
                coupling_max_in_conf: g.coupling_max_in_conf,
                sloc: a.sloc,
                cognitive_complexity: a.cognitive_complexity,
                max_func_cognitive: a.max_func_cognitive,
                worst_func_name: a.worst_func_name.clone(),
                worst_func_line: a.worst_func_line,
                cog_density: a.cog_density,
                max_nesting: a.max_nesting,
                max_func_lines: a.max_func_lines,
                func_count: a.func_count,
                satd_count: a.satd_count,
                contract_decl_count: a.contract_decl_count,
                is_interface: a.is_interface,
            }
        }
    }

    #[pyclass(get_all)]
    #[derive(Clone)]
    pub struct PyCouplingPair {
        pub file_a: String,
        pub file_b: String,
        pub co_changes: usize,
        pub confidence_a_to_b: f64,
        pub confidence_b_to_a: f64,
        pub cross_boundary: bool,
    }

    impl From<CouplingPair> for PyCouplingPair {
        fn from(p: CouplingPair) -> Self {
            Self {
                file_a: p.file_a,
                file_b: p.file_b,
                co_changes: p.co_changes,
                confidence_a_to_b: p.confidence_a_to_b,
                confidence_b_to_a: p.confidence_b_to_a,
                cross_boundary: p.cross_boundary,
            }
        }
    }

    #[pyclass(get_all)]
    #[derive(Clone)]
    pub struct PyRepoSnapshot {
        pub total_commits: usize,
        pub top_author_share: f64,
        pub files: Vec<PyFileSnapshot>,
        pub coupling_pairs: Vec<PyCouplingPair>,
        pub elapsed_ms: f64,
    }

    #[pyclass(get_all)]
    #[derive(Clone)]
    pub struct PyTemporalRow {
        pub t1: PyFileSnapshot,
        pub t2_commits: usize,
        pub t2_fix_commits: usize,
        pub t2_rework_lines: usize,
        pub t2_churn_lines: usize,
    }

    #[pyclass(get_all)]
    #[derive(Clone)]
    pub struct PyBacktestData {
        pub total_commits: usize,
        pub top_author_share: f64,
        pub t1_commits: usize,
        pub t2_commits: usize,
        pub t3_commits: usize,
        pub split_sha: String,
        pub split_ts: i64,
        /// Training rows (T1 -> T2) used to calibrate pillar weights.
        pub rows: Vec<PyTemporalRow>,
        /// Strictly out-of-sample rows (T1+T2 -> T3) to audit frozen weights.
        /// Empty when history is too short for 3 windows (warned in Python).
        pub eval_rows: Vec<PyTemporalRow>,
        pub eval_split_sha: String,
        pub eval_split_ts: i64,
        pub elapsed_ms: f64,
    }

    #[pyclass(get_all)]
    pub struct PyFullAnalysis {
        pub snapshot: PyRepoSnapshot,
        pub backtest: PyBacktestData,
        pub elapsed_ms: f64,
    }

    #[pyclass(get_all)]
    #[derive(Clone)]
    pub struct PyAstDelta {
        pub path: String,
        pub before_sloc: Option<usize>,
        pub after_sloc: Option<usize>,
        pub before_max_func_cog: Option<usize>,
        pub after_max_func_cog: Option<usize>,
        pub after_worst_func_name: Option<String>,
        pub after_worst_func_line: Option<usize>,
        pub before_cog: Option<usize>,
        pub after_cog: Option<usize>,
        pub before_max_nesting: Option<usize>,
        pub after_max_nesting: Option<usize>,
        pub is_interface: bool,
    }

    #[pyclass(get_all)]
    pub struct PyDiffResult {
        pub changed_files: Vec<String>,
        pub ast_deltas: Vec<PyAstDelta>,
        pub elapsed_ms: f64,
    }

    fn build_snapshot(
        path: &Path,
        commits: &[crate::git::CommitRecord],
        min_commits: usize,
        rework_days: u64,
        min_co_changes: usize,
        half_life_days: f64,
        include_tests: bool,
    ) -> PyRepoSnapshot {
        let started = Instant::now();
        let (git_map, pairs) = aggregate_git_signals(
            commits,
            rework_days,
            min_co_changes,
            half_life_days,
            include_tests,
        );

        let candidates: Vec<String> = git_map
            .iter()
            .filter(|(p, g)| {
                g.commits >= min_commits
                    && path.join(p).is_file()
                    && (include_tests || !is_test_or_noise(p))
            })
            .map(|(p, _)| p.clone())
            .collect();

        let ast_map = extract_ast_files(path, &candidates);
        let mut files = Vec::with_capacity(ast_map.len());
        for p in &candidates {
            if let (Some(g), Some(a)) = (git_map.get(p), ast_map.get(p)) {
                files.push(PyFileSnapshot::from_parts(g, a));
            }
        }

        let coupling_pairs = pairs
            .into_iter()
            .filter(|pair| ast_map.contains_key(&pair.file_a) && ast_map.contains_key(&pair.file_b))
            .map(PyCouplingPair::from)
            .collect();

        PyRepoSnapshot {
            total_commits: commits.len(),
            top_author_share: compute_top_author_share(commits),
            files,
            coupling_pairs,
            elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn build_temporal_rows(
        path: &Path,
        feature_commits: &[crate::git::CommitRecord],
        target_commits: &[crate::git::CommitRecord],
        commits_after_split: &[crate::git::CommitRecord],
        min_commits: usize,
        rework_days: u64,
        min_co_changes: usize,
        half_life_days: f64,
        include_tests: bool,
    ) -> Result<(Vec<PyTemporalRow>, String, i64), String> {
        let split_sha = feature_commits
            .last()
            .map(|c| c.sha.clone())
            .unwrap_or_default();
        let split_ts = feature_commits.last().map_or(0, |c| c.ts);

        let (feat_git, _) = aggregate_git_signals(
            feature_commits,
            rework_days,
            min_co_changes,
            half_life_days,
            include_tests,
        );
        let (tgt_git, _) = aggregate_git_signals(
            target_commits,
            rework_days,
            min_co_changes,
            0.0,
            include_tests,
        );

        let candidates: Vec<String> = feat_git
            .iter()
            .filter(|(p, g)| {
                g.commits >= min_commits
                    && path.join(p).is_file()
                    && (include_tests || !is_test_or_noise(p))
            })
            .map(|(p, _)| p.clone())
            .collect();

        let head_to_split = map_head_paths_to_past(&candidates, commits_after_split);
        let feat_ast = extract_ast_at_commit(path, &split_sha, &head_to_split)?;

        let mut rows = Vec::with_capacity(feat_ast.len());
        for p in &candidates {
            if let (Some(g1), Some(a1)) = (feat_git.get(p), feat_ast.get(p)) {
                let g2 = tgt_git.get(p);
                rows.push(PyTemporalRow {
                    t1: PyFileSnapshot::from_parts(g1, a1),
                    t2_commits: g2.map_or(0, |x| x.commits),
                    t2_fix_commits: g2.map_or(0, |x| x.fix_commits),
                    t2_rework_lines: g2.map_or(0, |x| x.early_rework_lines),
                    t2_churn_lines: g2.map_or(0, |x| x.churn_lines),
                });
            }
        }
        Ok((rows, split_sha, split_ts))
    }

    #[allow(clippy::too_many_arguments)]
    fn build_backtest(
        path: &Path,
        commits: &[crate::git::CommitRecord],
        min_commits: usize,
        rework_days: u64,
        split_ratio: f64,
        min_co_changes: usize,
        half_life_days: f64,
        include_tests: bool,
    ) -> Result<PyBacktestData, String> {
        let started = Instant::now();
        let total_commits = commits.len();
        let top_author_share = compute_top_author_share(commits);

        if total_commits < 20 {
            return Ok(PyBacktestData {
                total_commits,
                top_author_share,
                t1_commits: 0,
                t2_commits: 0,
                t3_commits: 0,
                split_sha: String::new(),
                split_ts: 0,
                rows: Vec::new(),
                eval_rows: Vec::new(),
                eval_split_sha: String::new(),
                eval_split_ts: 0,
                elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
            });
        }

        // 3-window rolling-origin validation when history is long enough (>= 60 commits):
        // - Fit weights: T1 (0..40%) -> T2 (40%..70%)
        // - Strictly out-of-sample evaluation: T1+T2 (0..70%) -> T3 (70%..100%)
        if total_commits >= 60 {
            let cut1 = ((total_commits as f64) * 0.40) as usize;
            let cut2 = ((total_commits as f64) * 0.70) as usize;
            let cut1 = cut1.clamp(10, total_commits - 20);
            let cut2 = cut2.clamp(cut1 + 10, total_commits - 10);

            let (fit_rows, split_sha, split_ts) = build_temporal_rows(
                path,
                &commits[..cut1],
                &commits[cut1..cut2],
                &commits[cut1..],
                min_commits,
                rework_days,
                min_co_changes,
                half_life_days,
                include_tests,
            )?;

            let (eval_rows, eval_split_sha, eval_split_ts) = build_temporal_rows(
                path,
                &commits[..cut2],
                &commits[cut2..],
                &commits[cut2..],
                min_commits,
                rework_days,
                min_co_changes,
                half_life_days,
                include_tests,
            )?;

            return Ok(PyBacktestData {
                total_commits,
                top_author_share,
                t1_commits: cut1,
                t2_commits: cut2 - cut1,
                t3_commits: total_commits - cut2,
                split_sha,
                split_ts,
                rows: fit_rows,
                eval_rows,
                eval_split_sha,
                eval_split_ts,
                elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
            });
        }

        // 2-window fallback for small repos (< 60 commits); Python labels results in-sample.
        let split_idx = ((total_commits as f64) * split_ratio.clamp(0.2, 0.85)) as usize;
        let split_idx = split_idx.clamp(1, total_commits - 1);
        let (rows, split_sha, split_ts) = build_temporal_rows(
            path,
            &commits[..split_idx],
            &commits[split_idx..],
            &commits[split_idx..],
            min_commits,
            rework_days,
            min_co_changes,
            half_life_days,
            include_tests,
        )?;

        Ok(PyBacktestData {
            total_commits,
            top_author_share,
            t1_commits: split_idx,
            t2_commits: total_commits - split_idx,
            t3_commits: 0,
            split_sha,
            split_ts,
            rows,
            eval_rows: Vec::new(),
            eval_split_sha: String::new(),
            eval_split_ts: 0,
            elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
        })
    }

    #[pyfunction]
    #[pyo3(signature = (repo_path, max_commits=2500, min_commits=3, rework_days=14, min_co_changes=3, half_life_days=180.0, include_tests=false))]
    #[allow(clippy::too_many_arguments)]
    fn analyze_repo(
        py: Python<'_>,
        repo_path: &str,
        max_commits: usize,
        min_commits: usize,
        rework_days: u64,
        min_co_changes: usize,
        half_life_days: f64,
        include_tests: bool,
    ) -> PyResult<PyRepoSnapshot> {
        let path = Path::new(repo_path).to_path_buf();
        py.allow_threads(move || {
            let started = Instant::now();
            let commits = load_git_commits(&path, max_commits).map_err(PyRuntimeError::new_err)?;
            let mut snap = build_snapshot(
                &path,
                &commits,
                min_commits,
                rework_days,
                min_co_changes,
                half_life_days,
                include_tests,
            );
            snap.elapsed_ms = started.elapsed().as_secs_f64() * 1000.0;
            Ok(snap)
        })
    }

    #[pyfunction]
    #[pyo3(signature = (repo_path, max_commits=2500, min_commits=3, rework_days=14, split_ratio=0.55, min_co_changes=3, half_life_days=180.0, include_tests=false))]
    #[allow(clippy::too_many_arguments)]
    fn backtest_repo(
        py: Python<'_>,
        repo_path: &str,
        max_commits: usize,
        min_commits: usize,
        rework_days: u64,
        split_ratio: f64,
        min_co_changes: usize,
        half_life_days: f64,
        include_tests: bool,
    ) -> PyResult<PyBacktestData> {
        let path = Path::new(repo_path).to_path_buf();
        py.allow_threads(move || {
            let started = Instant::now();
            let commits = load_git_commits(&path, max_commits).map_err(PyRuntimeError::new_err)?;
            let mut bt = build_backtest(
                &path,
                &commits,
                min_commits,
                rework_days,
                split_ratio,
                min_co_changes,
                half_life_days,
                include_tests,
            )
            .map_err(PyRuntimeError::new_err)?;
            bt.elapsed_ms = started.elapsed().as_secs_f64() * 1000.0;
            Ok(bt)
        })
    }

    #[pyfunction]
    #[pyo3(signature = (repo_path, max_commits=2500, min_commits=3, rework_days=14, split_ratio=0.55, min_co_changes=3, half_life_days=180.0, include_tests=false))]
    #[allow(clippy::too_many_arguments)]
    fn analyze_with_backtest(
        py: Python<'_>,
        repo_path: &str,
        max_commits: usize,
        min_commits: usize,
        rework_days: u64,
        split_ratio: f64,
        min_co_changes: usize,
        half_life_days: f64,
        include_tests: bool,
    ) -> PyResult<PyFullAnalysis> {
        let path = Path::new(repo_path).to_path_buf();
        py.allow_threads(move || {
            let started = Instant::now();
            let commits = load_git_commits(&path, max_commits).map_err(PyRuntimeError::new_err)?;
            let snapshot = build_snapshot(
                &path,
                &commits,
                min_commits,
                rework_days,
                min_co_changes,
                half_life_days,
                include_tests,
            );
            let backtest = build_backtest(
                &path,
                &commits,
                min_commits,
                rework_days,
                split_ratio,
                min_co_changes,
                half_life_days,
                include_tests,
            )
            .map_err(PyRuntimeError::new_err)?;
            Ok(PyFullAnalysis {
                snapshot,
                backtest,
                elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
            })
        })
    }

    #[pyfunction]
    #[pyo3(signature = (repo_path, base_ref, head_ref=None, include_tests=false))]
    fn diff_repo_ast(
        py: Python<'_>,
        repo_path: &str,
        base_ref: &str,
        head_ref: Option<&str>,
        include_tests: bool,
    ) -> PyResult<PyDiffResult> {
        let path = Path::new(repo_path).to_path_buf();
        let base = base_ref.to_string();
        let head = head_ref.map(str::to_string);

        py.allow_threads(move || {
            let started = Instant::now();
            let changed_pairs = list_changed_files_with_renames(&path, &base, head.as_deref())
                .map_err(PyRuntimeError::new_err)?;
            let changed_files: Vec<String> = changed_pairs
                .iter()
                .map(|(_, new_p)| new_p.clone())
                .collect();

            let supported: Vec<(Option<String>, String)> = changed_pairs
                .into_iter()
                .filter(|(_, p)| is_supported_source(p) && (include_tests || !is_test_or_noise(p)))
                .collect();

            let base_path_map: std::collections::HashMap<String, String> = supported
                .iter()
                .filter_map(|(old_p, new_p)| {
                    old_p.as_ref().map(|op| (new_p.clone(), op.clone()))
                })
                .collect();
            let head_paths: Vec<String> = supported.iter().map(|(_, p)| p.clone()).collect();
            let head_path_map: std::collections::HashMap<String, String> = head_paths
                .iter()
                .map(|p| (p.clone(), p.clone()))
                .collect();

            let before_map = extract_ast_at_commit(&path, &base, &base_path_map)
                .map_err(PyRuntimeError::new_err)?;
            let after_map = match head.as_deref() {
                Some(h) => extract_ast_at_commit(&path, h, &head_path_map)
                    .map_err(PyRuntimeError::new_err)?,
                None => extract_ast_files(&path, &head_paths),
            };

            let mut ast_deltas = Vec::with_capacity(head_paths.len());
            for p in &head_paths {
                let b = before_map.get(p);
                let a = after_map.get(p);
                let is_iface = a.map_or_else(|| b.is_some_and(|x| x.is_interface), |x| x.is_interface);
                ast_deltas.push(PyAstDelta {
                    path: p.clone(),
                    before_sloc: b.map(|x| x.sloc),
                    after_sloc: a.map(|x| x.sloc),
                    before_max_func_cog: b.map(|x| x.max_func_cognitive),
                    after_max_func_cog: a.map(|x| x.max_func_cognitive),
                    after_worst_func_name: a.map(|x| x.worst_func_name.clone()),
                    after_worst_func_line: a.map(|x| x.worst_func_line),
                    before_cog: b.map(|x| x.cognitive_complexity),
                    after_cog: a.map(|x| x.cognitive_complexity),
                    before_max_nesting: b.map(|x| x.max_nesting),
                    after_max_nesting: a.map(|x| x.max_nesting),
                    is_interface: is_iface,
                });
            }

            Ok(PyDiffResult {
                changed_files,
                ast_deltas,
                elapsed_ms: started.elapsed().as_secs_f64() * 1000.0,
            })
        })
    }

    #[pymodule]
    fn _core(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add_class::<PyFileSnapshot>()?;
        m.add_class::<PyCouplingPair>()?;
        m.add_class::<PyRepoSnapshot>()?;
        m.add_class::<PyTemporalRow>()?;
        m.add_class::<PyBacktestData>()?;
        m.add_class::<PyFullAnalysis>()?;
        m.add_class::<PyAstDelta>()?;
        m.add_class::<PyDiffResult>()?;
        m.add_function(wrap_pyfunction!(analyze_repo, m)?)?;
        m.add_function(wrap_pyfunction!(backtest_repo, m)?)?;
        m.add_function(wrap_pyfunction!(analyze_with_backtest, m)?)?;
        m.add_function(wrap_pyfunction!(diff_repo_ast, m)?)?;
        Ok(())
    }
}
