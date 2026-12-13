//! Exact hunk-level early rework tracking via line-interval coordinate transforms.
//!
//! In v0.1.0 we used a file-level proxy (deleting any line in a recently touched
//! file counted as rework even if it was at the opposite end of the file).
//! Here we track exact [start, end) intervals of recently added lines and shift
//! their coordinates commit by commit from unified-0 hunks `@@ -a,b +c,d @@`.

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Hunk {
    /// 1-based start in pre-commit file (0 when inserting at top of an empty file).
    pub old_start: usize,
    pub old_count: usize,
    /// 1-based start in post-commit file (0 when deleting the entire file).
    pub new_start: usize,
    pub new_count: usize,
}

impl Hunk {
    /// 0-based half-open interval [start, end) in pre-commit coordinates.
    /// For pure insertions (`old_count == 0`), the insertion point is exactly
    /// `old_start` (immediately after 1-based line `old_start`).
    pub fn pre_delete_range(self) -> (usize, usize) {
        if self.old_count == 0 {
            (self.old_start, self.old_start)
        } else {
            let start = self.old_start.saturating_sub(1);
            (start, start + self.old_count)
        }
    }

    /// 0-based half-open interval [start, end) in post-commit coordinates.
    pub fn post_insert_range(self) -> Option<(usize, usize)> {
        if self.new_count == 0 {
            return None;
        }
        let start = self.new_start.saturating_sub(1);
        Some((start, start + self.new_count))
    }

    pub fn line_delta(self) -> isize {
        self.new_count as isize - self.old_count as isize
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct AddedSpan {
    start: usize,
    end: usize,
    ts: i64,
}

#[derive(Debug, Default, Clone)]
pub struct FileReworkTracker {
    spans: Vec<AddedSpan>,
}

impl FileReworkTracker {
    /// Applies sorted hunks from a commit at `commit_ts` and returns the exact count
    /// of deleted/rewritten lines that overlapped code added within `window_secs`.
    pub fn apply_commit(&mut self, commit_ts: i64, window_secs: i64, hunks: &[Hunk]) -> usize {
        self.spans
            .retain(|s| commit_ts.saturating_sub(s.ts) <= window_secs);

        if hunks.is_empty() {
            return 0;
        }

        let mut rework_lines = 0usize;
        let mut next_spans: Vec<AddedSpan> = Vec::with_capacity(self.spans.len() + hunks.len());

        for span in &self.spans {
            let mut cur_start = span.start;
            let cur_end = span.end;
            let mut cum_shift: isize = 0;

            for hunk in hunks {
                let (d0, d1) = hunk.pre_delete_range();

                // Intact segment strictly before the hunk
                if cur_start < d0 {
                    let left_end = cur_end.min(d0);
                    push_shifted(&mut next_spans, cur_start, left_end, cum_shift, span.ts);
                    cur_start = left_end;
                }

                // Segment overlapping deleted or replaced lines
                if cur_start < cur_end && cur_start < d1 && cur_end > d0 {
                    let ov_start = cur_start.max(d0);
                    let ov_end = cur_end.min(d1);
                    rework_lines += ov_end - ov_start;
                    cur_start = ov_end;
                }

                cum_shift += hunk.line_delta();
                if cur_start >= cur_end {
                    break;
                }
            }

            // Tail surviving all hunks in this commit
            if cur_start < cur_end {
                push_shifted(&mut next_spans, cur_start, cur_end, cum_shift, span.ts);
            }
        }

        for hunk in hunks {
            if let Some((ins_start, ins_end)) = hunk.post_insert_range() {
                next_spans.push(AddedSpan {
                    start: ins_start,
                    end: ins_end,
                    ts: commit_ts,
                });
            }
        }

        // Sort and merge contiguous spans from the same commit to keep span count bounded
        next_spans.sort_unstable_by_key(|s| (s.start, s.end));
        let mut merged: Vec<AddedSpan> = Vec::with_capacity(next_spans.len());
        for span in next_spans {
            if let Some(last) = merged.last_mut()
                && last.ts == span.ts
                && last.end >= span.start
            {
                last.end = last.end.max(span.end);
                continue;
            }
            merged.push(span);
        }
        self.spans = merged;

        rework_lines
    }
}

fn push_shifted(out: &mut Vec<AddedSpan>, start: usize, end: usize, shift: isize, ts: i64) {
    if start >= end {
        return;
    }
    let s = (start as isize + shift).max(0) as usize;
    let e = (end as isize + shift).max(0) as usize;
    if s < e {
        out.push(AddedSpan { start: s, end: e, ts });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const DAY: i64 = 86_400;
    const WINDOW: i64 = 14 * DAY;

    #[test]
    fn unrelated_deletion_elsewhere_in_file_counts_zero_rework() {
        let mut tracker = FileReworkTracker::default();
        // Day 1: add 50 lines near the end of the file (lines 500..550)
        let r1 = tracker.apply_commit(
            DAY,
            WINDOW,
            &[Hunk {
                old_start: 499,
                old_count: 0,
                new_start: 500,
                new_count: 50,
            }],
        );
        assert_eq!(r1, 0);

        // Day 3: another dev deletes 30 legacy lines near the top (lines 10..40) -> zero overlap
        let r2 = tracker.apply_commit(
            3 * DAY,
            WINDOW,
            &[Hunk {
                old_start: 10,
                old_count: 30,
                new_start: 10,
                new_count: 0,
            }],
        );
        assert_eq!(r2, 0);
    }

    #[test]
    fn tracks_exact_overlap_after_coordinate_shift_above() {
        let mut tracker = FileReworkTracker::default();
        // Day 1: add 10 lines at 11..21 (0-based [10, 20))
        tracker.apply_commit(
            DAY,
            WINDOW,
            &[Hunk {
                old_start: 10,
                old_count: 0,
                new_start: 11,
                new_count: 10,
            }],
        );

        // Day 2: insert 5 lines at top -> block shifts to 16..26 (0-based [15, 25))
        let r_shift = tracker.apply_commit(
            2 * DAY,
            WINDOW,
            &[Hunk {
                old_start: 0,
                old_count: 0,
                new_start: 1,
                new_count: 5,
            }],
        );
        assert_eq!(r_shift, 0);

        // Day 5: rewrite lines 18..22 (4 lines) -> must detect exactly 4 rework lines
        let r_hit = tracker.apply_commit(
            5 * DAY,
            WINDOW,
            &[Hunk {
                old_start: 18,
                old_count: 4,
                new_start: 18,
                new_count: 6,
            }],
        );
        assert_eq!(r_hit, 4);
    }

    #[test]
    fn insertion_inside_recent_span_splits_without_false_rework() {
        let mut tracker = FileReworkTracker::default();
        // Add 10 lines at 11..21 ([10, 20))
        tracker.apply_commit(
            DAY,
            WINDOW,
            &[Hunk {
                old_start: 10,
                old_count: 0,
                new_start: 11,
                new_count: 10,
            }],
        );

        // Insert 3 lines in the middle (after line 15) -> 0 rework
        let r_ins = tracker.apply_commit(
            2 * DAY,
            WINDOW,
            &[Hunk {
                old_start: 15,
                old_count: 0,
                new_start: 16,
                new_count: 3,
            }],
        );
        assert_eq!(r_ins, 0);

        // Day 4: delete lines 19..24 (shifted second half [18, 23)) -> exactly 5 rework lines
        let r_del = tracker.apply_commit(
            4 * DAY,
            WINDOW,
            &[Hunk {
                old_start: 19,
                old_count: 5,
                new_start: 19,
                new_count: 0,
            }],
        );
        assert_eq!(r_del, 5);
    }

    #[test]
    fn expires_spans_outside_rework_window() {
        let mut tracker = FileReworkTracker::default();
        tracker.apply_commit(
            DAY,
            WINDOW,
            &[Hunk {
                old_start: 0,
                old_count: 0,
                new_start: 1,
                new_count: 20,
            }],
        );
        // Day 20 (> 14 days): deleting those lines is no longer early rework
        let r = tracker.apply_commit(
            20 * DAY,
            WINDOW,
            &[Hunk {
                old_start: 1,
                old_count: 20,
                new_start: 1,
                new_count: 0,
            }],
        );
        assert_eq!(r, 0);
    }
}
