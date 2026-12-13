use std::collections::{HashMap, HashSet};
use std::f64::consts::LN_2;
use std::sync::LazyLock;

use regex::Regex;

use crate::ast::is_supported_source;
use crate::git::rework::FileReworkTracker;
use crate::git::{is_cross_boundary, is_test_or_noise, CommitRecord, CouplingPair, FileGitSignals};

static FIX_COMMIT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(fix|fixes|fixed|bug|bugfix|hotfix|revert|regression|crash|broken|workaround)\b")
        .expect("regex valido")
});

// Large formatting sweeps or global renames pollute temporal co-change coupling.
const MAX_FILES_FOR_COUPLING: usize = 15;
const COUPLING_CONF_THRESHOLD: f64 = 0.40;

fn time_decay_weight(commit_ts: i64, ref_ts: i64, half_life_days: f64) -> f64 {
    if half_life_days <= 0.0 || commit_ts >= ref_ts {
        return 1.0;
    }
    let age_days = (ref_ts - commit_ts) as f64 / 86_400.0;
    (-LN_2 * age_days / half_life_days).exp()
}

pub fn compute_top_author_share(commits_chrono: &[CommitRecord]) -> f64 {
    if commits_chrono.is_empty() {
        return 0.0;
    }
    let mut counts: HashMap<&str, usize> = HashMap::new();
    for c in commits_chrono {
        *counts.entry(c.author.as_str()).or_insert(0) += 1;
    }
    let max_c = counts.values().copied().max().unwrap_or(0);
    max_c as f64 / commits_chrono.len() as f64
}

pub fn aggregate_git_signals(
    commits_chrono: &[CommitRecord],
    rework_window_days: u64,
    min_co_changes: usize,
    half_life_days: f64,
    include_tests: bool,
) -> (HashMap<String, FileGitSignals>, Vec<CouplingPair>) {
    let mut commits_by_file: HashMap<String, usize> = HashMap::new();
    let mut added_by_file: HashMap<String, usize> = HashMap::new();
    let mut deleted_by_file: HashMap<String, usize> = HashMap::new();
    let mut decayed_commits: HashMap<String, f64> = HashMap::new();
    let mut decayed_churn: HashMap<String, f64> = HashMap::new();
    let mut decayed_fixes: HashMap<String, f64> = HashMap::new();
    let mut authors_by_file: HashMap<String, HashSet<String>> = HashMap::new();
    let mut fix_by_file: HashMap<String, usize> = HashMap::new();

    // Per-file exact line-interval rework tracker
    let mut rework_trackers: HashMap<String, FileReworkTracker> = HashMap::new();
    let mut rework_deleted: HashMap<String, usize> = HashMap::new();
    let mut pair_counts: HashMap<(String, String), usize> = HashMap::new();
    let mut pair_decayed: HashMap<(String, String), f64> = HashMap::new();

    // Deterministic clock: anchor on the window's final commit (never SystemTime::now)
    // so T1 -> T2 backtests remain reproducible with zero temporal leakage.
    let ref_ts = commits_chrono.last().map_or(0, |c| c.ts);
    let window_secs = (rework_window_days as i64) * 86_400;

    for commit in commits_chrono {
        let is_fix = FIX_COMMIT_RE.is_match(&commit.subject);
        let decay = time_decay_weight(commit.ts, ref_ts, half_life_days);
        let mut touched_sources: Vec<String> = Vec::new();

        for ch in &commit.changes {
            if !is_supported_source(&ch.head_path) {
                continue;
            }
            if !include_tests && is_test_or_noise(&ch.head_path) {
                continue;
            }
            let path = &ch.head_path;
            touched_sources.push(path.clone());

            *commits_by_file.entry(path.clone()).or_insert(0) += 1;
            *added_by_file.entry(path.clone()).or_insert(0) += ch.added;
            *deleted_by_file.entry(path.clone()).or_insert(0) += ch.deleted;
            *decayed_commits.entry(path.clone()).or_insert(0.0) += decay;
            *decayed_churn.entry(path.clone()).or_insert(0.0) += (ch.added + ch.deleted) as f64 * decay;
            authors_by_file
                .entry(path.clone())
                .or_default()
                .insert(commit.author.clone());
            if is_fix {
                *fix_by_file.entry(path.clone()).or_insert(0) += 1;
                *decayed_fixes.entry(path.clone()).or_insert(0.0) += decay;
            }

            let tracker = rework_trackers.entry(path.clone()).or_default();
            let hit = tracker.apply_commit(commit.ts, window_secs, &ch.hunks);
            if hit > 0 {
                *rework_deleted.entry(path.clone()).or_insert(0) += hit;
            }
        }

        touched_sources.sort();
        touched_sources.dedup();
        if (2..=MAX_FILES_FOR_COUPLING).contains(&touched_sources.len()) {
            for i in 0..touched_sources.len() {
                for j in (i + 1)..touched_sources.len() {
                    let key = (touched_sources[i].clone(), touched_sources[j].clone());
                    *pair_counts.entry(key.clone()).or_insert(0) += 1;
                    *pair_decayed.entry(key).or_insert(0.0) += decay;
                }
            }
        }
    }

    let mut out_partners: HashMap<String, usize> = HashMap::new();
    let mut in_partners: HashMap<String, usize> = HashMap::new();
    let mut cochange_load: HashMap<String, usize> = HashMap::new();
    let mut cross_boundary_load: HashMap<String, usize> = HashMap::new();
    let mut decayed_cochange_load: HashMap<String, f64> = HashMap::new();
    let mut max_in_conf: HashMap<String, f64> = HashMap::new();
    let mut strong_pairs: Vec<CouplingPair> = Vec::new();

    for ((fa, fb), co_count) in pair_counts {
        if co_count < min_co_changes {
            continue;
        }
        let ca = *commits_by_file.get(&fa).unwrap_or(&1) as f64;
        let cb = *commits_by_file.get(&fb).unwrap_or(&1) as f64;
        let conf_ab = co_count as f64 / ca; // P(B | A)
        let conf_ba = co_count as f64 / cb; // P(A | B)
        let cross = is_cross_boundary(&fa, &fb);
        let dec_co = *pair_decayed.get(&(fa.clone(), fb.clone())).unwrap_or(&0.0);

        *cochange_load.entry(fa.clone()).or_insert(0) += co_count;
        *cochange_load.entry(fb.clone()).or_insert(0) += co_count;
        *decayed_cochange_load.entry(fa.clone()).or_insert(0.0) += dec_co;
        *decayed_cochange_load.entry(fb.clone()).or_insert(0.0) += dec_co;
        if cross {
            *cross_boundary_load.entry(fa.clone()).or_insert(0) += co_count;
            *cross_boundary_load.entry(fb.clone()).or_insert(0) += co_count;
        }

        let entry_a = max_in_conf.entry(fa.clone()).or_insert(0.0);
        *entry_a = entry_a.max(conf_ba);
        let entry_b = max_in_conf.entry(fb.clone()).or_insert(0.0);
        *entry_b = entry_b.max(conf_ab);

        if conf_ab >= COUPLING_CONF_THRESHOLD {
            *out_partners.entry(fa.clone()).or_insert(0) += 1;
            *in_partners.entry(fb.clone()).or_insert(0) += 1;
        }
        if conf_ba >= COUPLING_CONF_THRESHOLD {
            *out_partners.entry(fb.clone()).or_insert(0) += 1;
            *in_partners.entry(fa.clone()).or_insert(0) += 1;
        }

        if conf_ab.max(conf_ba) >= COUPLING_CONF_THRESHOLD {
            strong_pairs.push(CouplingPair {
                file_a: fa,
                file_b: fb,
                co_changes: co_count,
                confidence_a_to_b: conf_ab,
                confidence_b_to_a: conf_ba,
                cross_boundary: cross,
            });
        }
    }

    // Slightly boost cross-boundary pairs (1.25x): coupling across module boundaries
    // usually signals deeper architectural debt than two adjacent files.
    strong_pairs.sort_by(|a, b| {
        let bonus_a = if a.cross_boundary { 1.25 } else { 1.0 };
        let bonus_b = if b.cross_boundary { 1.25 } else { 1.0 };
        let sa = (a.co_changes as f64) * a.confidence_a_to_b.max(a.confidence_b_to_a) * bonus_a;
        let sb = (b.co_changes as f64) * b.confidence_a_to_b.max(b.confidence_b_to_a) * bonus_b;
        sb.total_cmp(&sa)
    });

    let mut signals = HashMap::with_capacity(commits_by_file.len());
    for (path, commits) in commits_by_file {
        let added = *added_by_file.get(&path).unwrap_or(&0);
        let deleted = *deleted_by_file.get(&path).unwrap_or(&0);
        let fixes = *fix_by_file.get(&path).unwrap_or(&0);
        let rework_lines = *rework_deleted.get(&path).unwrap_or(&0);
        let rework_rate = if added > 0 {
            (rework_lines as f64 / added as f64).min(1.0)
        } else {
            0.0
        };

        signals.insert(
            path.clone(),
            FileGitSignals {
                path: path.clone(),
                commits,
                churn_lines: added + deleted,
                added_lines: added,
                deleted_lines: deleted,
                decayed_commits: *decayed_commits.get(&path).unwrap_or(&0.0),
                decayed_churn: *decayed_churn.get(&path).unwrap_or(&0.0),
                decayed_fixes: *decayed_fixes.get(&path).unwrap_or(&0.0),
                decayed_cochanges: *decayed_cochange_load.get(&path).unwrap_or(&0.0),
                authors: authors_by_file.get(&path).map_or(0, HashSet::len),
                fix_commits: fixes,
                fix_ratio: fixes as f64 / commits as f64,
                early_rework_rate: rework_rate,
                early_rework_lines: rework_lines,
                out_coupled_partners: *out_partners.get(&path).unwrap_or(&0),
                in_coupled_partners: *in_partners.get(&path).unwrap_or(&0),
                coupling_cochanges: *cochange_load.get(&path).unwrap_or(&0),
                cross_boundary_cochanges: *cross_boundary_load.get(&path).unwrap_or(&0),
                coupling_max_in_conf: *max_in_conf.get(&path).unwrap_or(&0.0),
            },
        );
    }

    (signals, strong_pairs)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::git::rework::Hunk;
    use crate::git::FileChange;

    fn make_commit(
        ts: i64,
        author: &str,
        subject: &str,
        files: &[(&str, Vec<Hunk>)],
    ) -> CommitRecord {
        CommitRecord {
            sha: format!("sha{ts}"),
            ts,
            author: author.to_string(),
            subject: subject.to_string(),
            changes: files
                .iter()
                .map(|(p, hunks)| {
                    let added = hunks.iter().map(|h| h.new_count).sum();
                    let deleted = hunks.iter().map(|h| h.old_count).sum();
                    FileChange {
                        added,
                        deleted,
                        head_path: (*p).to_string(),
                        old_path: (*p).to_string(),
                        new_path: (*p).to_string(),
                        hunks: hunks.clone(),
                    }
                })
                .collect(),
        }
    }

    #[test]
    fn tracks_in_coupling_cross_boundary_and_exact_hunk_rework() {
        let day = 86_400;
        let commits = vec![
            make_commit(
                day,
                "a@x.com",
                "feat core",
                &[
                    (
                        "core/hub.rs",
                        vec![Hunk {
                            old_start: 100,
                            old_count: 0,
                            new_start: 101,
                            new_count: 100,
                        }],
                    ),
                    (
                        "billing/leaf.rs",
                        vec![Hunk {
                            old_start: 0,
                            old_count: 0,
                            new_start: 1,
                            new_count: 20,
                        }],
                    ),
                ],
            ),
            make_commit(
                3 * day,
                "b@x.com",
                "fix hub bug",
                &[
                    (
                        "core/hub.rs",
                        vec![
                            Hunk {
                                old_start: 10,
                                old_count: 25,
                                new_start: 10,
                                new_count: 0,
                            },
                            Hunk {
                                old_start: 110,
                                old_count: 40,
                                new_start: 85,
                                new_count: 10,
                            },
                        ],
                    ),
                    (
                        "billing/leaf.rs",
                        vec![Hunk {
                            old_start: 5,
                            old_count: 2,
                            new_start: 5,
                            new_count: 5,
                        }],
                    ),
                ],
            ),
            make_commit(
                5 * day,
                "c@x.com",
                "update leaf",
                &[
                    (
                        "core/hub.rs",
                        vec![Hunk {
                            old_start: 1,
                            old_count: 0,
                            new_start: 2,
                            new_count: 5,
                        }],
                    ),
                    (
                        "billing/leaf.rs",
                        vec![Hunk {
                            old_start: 1,
                            old_count: 1,
                            new_start: 1,
                            new_count: 8,
                        }],
                    ),
                ],
            ),
            make_commit(
                30 * day,
                "a@x.com",
                "touch hub only",
                &[(
                    "core/hub.rs",
                    vec![Hunk {
                        old_start: 1,
                        old_count: 5,
                        new_start: 1,
                        new_count: 20,
                    }],
                )],
            ),
            make_commit(
                40 * day,
                "a@x.com",
                "touch hub again",
                &[(
                    "core/hub.rs",
                    vec![Hunk {
                        old_start: 1,
                        old_count: 0,
                        new_start: 2,
                        new_count: 15,
                    }],
                )],
            ),
            make_commit(
                50 * day,
                "a@x.com",
                "touch hub 3",
                &[(
                    "core/hub.rs",
                    vec![Hunk {
                        old_start: 1,
                        old_count: 0,
                        new_start: 2,
                        new_count: 10,
                    }],
                )],
            ),
        ];

        let (signals, pairs) = aggregate_git_signals(&commits, 14, 3, 180.0, false);
        let hub = signals.get("core/hub.rs").expect("hub presente");
        let leaf = signals.get("billing/leaf.rs").expect("leaf presente");

        assert_eq!(hub.in_coupled_partners, 1);
        assert_eq!(hub.coupling_cochanges, 3);
        assert_eq!(hub.cross_boundary_cochanges, 3);
        assert_eq!(hub.authors, 3);
        assert_eq!(hub.fix_commits, 1);
        assert_eq!(hub.early_rework_lines, 40);
        assert_eq!(leaf.out_coupled_partners, 1);
        assert_eq!(pairs.len(), 1);
        assert!(pairs[0].cross_boundary);
    }

    #[test]
    fn exponential_time_decay_cools_down_old_commits() {
        let day = 86_400;
        let commits = vec![
            make_commit(
                0,
                "a@x.com",
                "old fix",
                &[(
                    "old.py",
                    vec![Hunk {
                        old_start: 0,
                        old_count: 0,
                        new_start: 1,
                        new_count: 100,
                    }],
                )],
            ),
            make_commit(
                180 * day,
                "a@x.com",
                "recent fix",
                &[(
                    "recent.py",
                    vec![Hunk {
                        old_start: 0,
                        old_count: 0,
                        new_start: 1,
                        new_count: 100,
                    }],
                )],
            ),
        ];

        let (signals, _) = aggregate_git_signals(&commits, 14, 3, 180.0, false);
        let old = signals.get("old.py").unwrap();
        let recent = signals.get("recent.py").unwrap();

        // With a 180-day half-life, a commit 180 days ago must weigh exactly 0.5x
        assert!((old.decayed_commits - 0.5).abs() < 1e-6);
        assert!((recent.decayed_commits - 1.0).abs() < 1e-6);
        assert!((old.decayed_churn - 50.0).abs() < 1e-6);
        assert!((recent.decayed_churn - 100.0).abs() < 1e-6);
    }

    #[test]
    fn test_files_do_not_inflate_production_coupling_when_excluded() {
        let day = 86_400;
        let h = vec![Hunk {
            old_start: 0,
            old_count: 0,
            new_start: 1,
            new_count: 5,
        }];
        let commits = vec![
            make_commit(day, "a@x.com", "feat 1", &[("src/auth.py", h.clone()), ("tests/test_auth.py", h.clone())]),
            make_commit(2 * day, "a@x.com", "feat 2", &[("src/auth.py", h.clone()), ("tests/test_auth.py", h.clone())]),
            make_commit(3 * day, "a@x.com", "feat 3", &[("src/auth.py", h.clone()), ("tests/test_auth.py", h.clone())]),
        ];

        let (signals, pairs) = aggregate_git_signals(&commits, 14, 3, 180.0, false);
        let auth = signals.get("src/auth.py").expect("auth presente");
        assert_eq!(auth.coupling_cochanges, 0);
        assert_eq!(auth.cross_boundary_cochanges, 0);
        assert_eq!(auth.in_coupled_partners, 0);
        assert!(pairs.is_empty());
    }
}
