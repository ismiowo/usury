use std::collections::HashMap;
use std::path::Path;
use std::process::Command;

use crate::git::rework::Hunk;
use crate::git::{CommitRecord, FileChange};

const RECORD_SEP: char = '\x1e';

fn normalize_git_path(raw: &str) -> String {
    raw.trim()
        .trim_matches('"')
        .replace('\\', "/")
        .replace("//", "/")
}

/// Parses a `diff --git a/<old> b/<new>` header, including quoted paths.
fn parse_diff_git_header(line: &str) -> Option<(String, String)> {
    let rest = line.strip_prefix("diff --git ")?;
    // Standard unquoted format: `a/foo.py b/bar.py`
    if let Some(after_a) = rest.strip_prefix("a/")
        && let Some((old_p, new_p)) = after_a.split_once(" b/")
    {
        return Some((normalize_git_path(old_p), normalize_git_path(new_p)));
    }
    // Quoted format (spaces or escapes): `"a/foo bar.py" "b/foo bar.py"`
    if let Some(after_q) = rest.strip_prefix("\"a/")
        && let Some((old_p, tail)) = after_q.split_once("\" \"b/")
    {
        let new_p = tail.strip_suffix('"').unwrap_or(tail);
        return Some((normalize_git_path(old_p), normalize_git_path(new_p)));
    }
    None
}

fn parse_range_token(tok: &str) -> Option<(usize, usize)> {
    if let Some((s, c)) = tok.split_once(',') {
        Some((s.parse().ok()?, c.parse().ok()?))
    } else {
        Some((tok.parse().ok()?, 1))
    }
}

/// Parsea cabeceras unified diff: `@@ -old_start[,old_count] +new_start[,new_count] @@ ...`
pub fn parse_hunk_header(line: &str) -> Option<Hunk> {
    let rest = line.strip_prefix("@@ -")?;
    let (range_part, _) = rest.split_once(" @@")?;
    let (old_tok, new_tok) = range_part.split_once(" +")?;
    let (old_start, old_count) = parse_range_token(old_tok)?;
    let (new_start, new_count) = parse_range_token(new_tok)?;
    Some(Hunk {
        old_start,
        old_count,
        new_start,
        new_count,
    })
}

struct PendingFileDiff {
    old_path: String,
    new_path: String,
    hunks: Vec<Hunk>,
    is_binary: bool,
}

fn flush_pending(
    pending: Option<PendingFileDiff>,
    rename_to_head: &mut HashMap<String, String>,
    out: &mut Vec<FileChange>,
) {
    let Some(f) = pending else {
        return;
    };
    if f.is_binary {
        return;
    }

    let head_path = rename_to_head
        .get(&f.new_path)
        .cloned()
        .unwrap_or_else(|| f.new_path.clone());
    if f.old_path != f.new_path {
        rename_to_head.insert(f.old_path.clone(), head_path.clone());
    }

    let added: usize = f.hunks.iter().map(|h| h.new_count).sum();
    let deleted: usize = f.hunks.iter().map(|h| h.old_count).sum();

    out.push(FileChange {
        added,
        deleted,
        head_path,
        old_path: f.old_path,
        new_path: f.new_path,
        hunks: f.hunks,
    });
}

/// Parses `git log -p --unified=0 --find-renames` output (newest -> oldest),
/// resolves renames forward to HEAD, and returns commits in chronological order.
/// Skips patch body lines (`+`/`-`) in O(1) and only inspects `diff --git`, `rename`,
/// and `@@ -a,b +c,d @@` headers to keep parsing fast.
pub fn parse_git_patch_output(stdout: &str) -> Vec<CommitRecord> {
    let mut newest_first: Vec<CommitRecord> = Vec::new();
    let mut rename_to_head: HashMap<String, String> = HashMap::new();

    for block in stdout.split(RECORD_SEP) {
        let block = block.trim_start_matches(['\r', '\n']);
        if block.is_empty() {
            continue;
        }
        let mut lines = block.lines();
        let Some(header_line) = lines.next() else {
            continue;
        };

        let mut header_parts = header_line.splitn(4, '|');
        let (Some(sha), Some(ts_str), Some(author), Some(subject)) = (
            header_parts.next(),
            header_parts.next(),
            header_parts.next(),
            header_parts.next(),
        ) else {
            continue;
        };
        let Ok(ts) = ts_str.trim().parse::<i64>() else {
            continue;
        };

        let mut changes: Vec<FileChange> = Vec::new();
        let mut current: Option<PendingFileDiff> = None;

        for line in lines {
            if line.starts_with("diff --git ") {
                flush_pending(current.take(), &mut rename_to_head, &mut changes);
                if let Some((old_p, new_p)) = parse_diff_git_header(line) {
                    current = Some(PendingFileDiff {
                        old_path: old_p,
                        new_path: new_p,
                        hunks: Vec::new(),
                        is_binary: false,
                    });
                }
            } else if let Some(ref mut cur) = current {
                if let Some(old_r) = line.strip_prefix("rename from ") {
                    cur.old_path = normalize_git_path(old_r);
                } else if let Some(new_r) = line.strip_prefix("rename to ") {
                    cur.new_path = normalize_git_path(new_r);
                } else if line.starts_with("Binary files ") || line == "GIT binary patch" {
                    cur.is_binary = true;
                } else if line.starts_with("@@ -")
                    && let Some(hunk) = parse_hunk_header(line)
                {
                    cur.hunks.push(hunk);
                }
            }
        }
        flush_pending(current.take(), &mut rename_to_head, &mut changes);

        if !changes.is_empty() {
            newest_first.push(CommitRecord {
                sha: sha.to_string(),
                ts,
                author: author.trim().to_ascii_lowercase(),
                subject: subject.to_string(),
                changes,
            });
        }
    }

    newest_first.reverse();
    newest_first
}

pub fn load_git_commits(repo_path: &Path, max_commits: usize) -> Result<Vec<CommitRecord>, String> {
    let pretty = format!("--pretty=format:{RECORD_SEP}%H|%ct|%ae|%s");
    let limit = format!("-n{max_commits}");
    // Derive globs directly from LanguageSpec so AST parsing and git pathspecs never drift.
    let globs = crate::ast::supported_glob_patterns();
    let output = Command::new("git")
        .arg("-C")
        .arg(repo_path)
        .arg("-c")
        .arg("core.quotepath=false")
        .arg("log")
        .arg(&limit)
        .arg("--no-merges")
        .arg("--find-renames")
        .arg("--unified=0")
        .arg("--no-color")
        .arg("-p")
        .arg(&pretty)
        .arg("--")
        .args(&globs)
        .output()
        .map_err(|e| format!("no se pudo ejecutar git log: {e}"))?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        return Err(format!("git log fallo en {}: {stderr}", repo_path.display()));
    }

    let stdout = String::from_utf8_lossy(&output.stdout);
    Ok(parse_git_patch_output(&stdout))
}

/// Rewinds renames from T2 to find each file's exact path at the T1/T2 split commit,
/// enabling historical AST extraction without temporal leakage.
pub fn map_head_paths_to_past(
    head_paths: &[String],
    future_commits_chrono: &[CommitRecord],
) -> HashMap<String, String> {
    let mut mapping: HashMap<String, String> = head_paths
        .iter()
        .map(|p| (p.clone(), p.clone()))
        .collect();

    for commit in future_commits_chrono.iter().rev() {
        for ch in &commit.changes {
            if ch.old_path != ch.new_path
                && let Some(current) = mapping.get_mut(&ch.head_path)
                && *current == ch.new_path
            {
                *current = ch.old_path.clone();
            }
        }
    }
    mapping
}

/// Lists changed files between `base_ref` and `head_ref` (or working tree when None),
/// preserving `(old_path_at_base, new_path_at_head)` across renames for accurate AST deltas.
pub fn list_changed_files_with_renames(
    repo_path: &Path,
    base_ref: &str,
    head_ref: Option<&str>,
) -> Result<Vec<(Option<String>, String)>, String> {
    let mut cmd = Command::new("git");
    cmd.arg("-C")
        .arg(repo_path)
        .arg("-c")
        .arg("core.quotepath=false")
        .arg("diff")
        .arg("--name-status")
        .arg("--find-renames")
        .arg("--diff-filter=ACMR");

    match head_ref {
        Some(head) => {
            cmd.arg(format!("{base_ref}...{head}"));
        }
        None => {
            cmd.arg(base_ref);
        }
    }

    let output = cmd
        .output()
        .map_err(|e| format!("no se pudo ejecutar git diff: {e}"))?;

    if !output.status.success() {
        let stderr = String::from_utf8_lossy(&output.stderr);
        return Err(format!("git diff fallo: {stderr}"));
    }

    let stdout = String::from_utf8_lossy(&output.stdout);
    let mut files: Vec<(Option<String>, String)> = Vec::new();
    for line in stdout.lines() {
        let mut parts = line.split('\t');
        let Some(status) = parts.next() else {
            continue;
        };
        if status.starts_with('R') || status.starts_with('C') {
            if let (Some(old_raw), Some(new_raw)) = (parts.next(), parts.next()) {
                let old_p = normalize_git_path(old_raw);
                let new_p = normalize_git_path(new_raw);
                if !new_p.is_empty() {
                    files.push((if old_p.is_empty() { None } else { Some(old_p) }, new_p));
                }
            }
        } else if let Some(path_raw) = parts.next() {
            let p = normalize_git_path(path_raw);
            if !p.is_empty() {
                let base_p = if status.starts_with('A') {
                    None
                } else {
                    Some(p.clone())
                };
                files.push((base_p, p));
            }
        }
    }
    files.sort_by(|a, b| a.1.cmp(&b.1));
    files.dedup_by(|a, b| a.1 == b.1);
    Ok(files)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_hunk_headers_with_implicit_and_explicit_counts() {
        assert_eq!(
            parse_hunk_header("@@ -10,4 +12,7 @@ fn demo()"),
            Some(Hunk {
                old_start: 10,
                old_count: 4,
                new_start: 12,
                new_count: 7,
            })
        );
        assert_eq!(
            parse_hunk_header("@@ -5 +5,0 @@"),
            Some(Hunk {
                old_start: 5,
                old_count: 1,
                new_start: 5,
                new_count: 0,
            })
        );
    }

    #[test]
    fn unwinds_chained_renames_and_extracts_hunks() {
        let raw = format!(
            "{sep}sha2|200|dev@x.com|rename b to c\n\
             diff --git a/src/b.py b/src/c.py\n\
             similarity index 90%\n\
             rename from src/b.py\n\
             rename to src/c.py\n\
             @@ -1,2 +1,3 @@\n\
             -old\n\
             +new1\n\
             +new2\n\
             {sep}sha1|100|dev@x.com|rename a to b\n\
             diff --git a/src/a.py b/src/b.py\n\
             rename from src/a.py\n\
             rename to src/b.py\n\
             @@ -0,0 +1,5 @@\n\
             +a\n",
            sep = RECORD_SEP
        );
        let commits = parse_git_patch_output(&raw);
        assert_eq!(commits.len(), 2);
        assert_eq!(commits[0].sha, "sha1");
        assert_eq!(commits[0].changes[0].head_path, "src/c.py");
        assert_eq!(commits[0].changes[0].added, 5);
        assert_eq!(commits[0].changes[0].hunks.len(), 1);

        assert_eq!(commits[1].sha, "sha2");
        assert_eq!(commits[1].changes[0].head_path, "src/c.py");
        assert_eq!(commits[1].changes[0].deleted, 2);
        assert_eq!(commits[1].changes[0].added, 3);

        let past = map_head_paths_to_past(&["src/c.py".to_string()], &commits[1..]);
        assert_eq!(past.get("src/c.py").map(String::as_str), Some("src/b.py"));
    }
}
