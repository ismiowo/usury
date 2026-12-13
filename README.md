# Usury

[![CI](https://github.com/ismiowo/usury/actions/workflows/ci.yml/badge.svg)](https://github.com/ismiowo/usury/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Rust + Python](https://img.shields.io/badge/Core-Rust%20%2B%20PyO3%20%28abi3%29-orange.svg)](#architecture)

> **Offline Git + AST technical debt engine with built-in out-of-sample self-auditing.**  
> Rust core (`PyO3` + `tree-sitter` + `rayon`) pinpointing exact hotspots, hunk-level rework, and forgotten co-changes in ~1s — verified against 5 baselines in Python.

![Usury offline HTML ledger report on BurntSushi/ripgrep](docs/assets/report-ripgrep.png)

---

## Why Usury Exists

Most technical debt tools fail developers for two reasons:
1. **Unvalidated rules**: static thresholds and composite scores rarely prove whether their top alerts actually predict future maintenance pain in *your* codebase.
2. **Metric theater**: invented "remediation hours" or "6-month TDR forecasts" destroy trust the first time they disagree with reality.

**Usury** combines **actionable structural + Git diagnostics** with **transparent self-auditing**:
- Runs **100% offline in ~1 second** on any local Git repository — no server, no database, no accounts.
- Goes beyond raw file-size rankings by pinpointing the **exact worst function and line** (`fn:line`), tracking **exact hunk-level early rework**, surfacing **cross-boundary temporal coupling**, and catching **forgotten co-changes on PR diffs** (`usury diff`).
- Audits itself on every run via **rolling-origin out-of-sample validation (`T1 -> T2` fit, `T2 -> T3` test)**: fits weights across 4 pillars using historical AST snapshots (`git cat-file --batch`), freezes them, and benchmarks strictly out-of-sample on unseen `T3` commits against **5 explicit baselines** (Random 20%, LOC-only, Static AST, Churn-only, and Fixed Global Prior) with **95% bootstrap confidence intervals**:
  1. **Movement** (time-decayed `churn` + `commits`)
  2. **Complexity Peak** (pinpointed `worst_func_name:line` + `max_func_cognitive` + `sloc` via `tree-sitter`)
  3. **Social Friction** (author fragmentation; automatically disabled in single-maintainer repos where top author >= 75% of commits)
  4. **Blast Radius** (incoming temporal change-coupling + cross-boundary co-change load)
- Tracks **exact hunk-level early rework** in Rust (`rust/src/git/rework.rs`): parses unified-0 diff hunks (`@@ -a,b +c,d @@`) and maintains line-interval coordinates across commits so deleting unrelated legacy lines elsewhere in a file produces zero false rework.
- Prints every baseline and caveat openly — including when a simpler baseline ties or edges ahead on raw Top-20% capture, and disclosing prominently that "bug fixes" are inferred from commit-message keywords (`fix`, `bug`, `revert`, `regression`), not SZZ root-cause tracing.

---

## Real Rolling Out-of-Sample Benchmarks (`T1 -> T2` fit, `T2 -> T3` test)

Reproducible via `python scripts/bench.py <repo1> <repo2> ...` (Windows x64 MSVC release build, `--max-commits 2500`, `--half-life-days 180`):

| Repository | Core (ms) | Held-out N (T3) | OOS rho [95% CI] | Usury [95% CI] (Lift vs 20%) | Fixed Prior | Churn Only | Static AST | LOC Only |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **pallets/flask** *(Python)* | 1,046 | 19 | `+0.77 [+0.42,+0.92]` | **54.8%** `[33-76%]` (**2.7x**) | 54.8% | 52.4% | 56.0% | 61.9% |
| **pallets/werkzeug** *(Python)* | 1,445 | 29 | `+0.60 [+0.23,+0.90]` | **36.5%** `[22-56%]` (**1.8x**) | 36.5% | 38.5% | 36.5% | 36.5% |
| **BurntSushi/ripgrep** *(Rust)* | 962 | 58 | `+0.62 [+0.40,+0.74]` | **50.6%** `[32-64%]` (**2.5x**) | 50.6% | 43.4% | 51.8% | 42.2% |

**What these numbers honestly show:**
- Across all three repositories, the lower bound of Usury's 95% bootstrap CI stays strictly above the 20% random baseline (`1.8x` to `2.7x` lift).
- On small-to-medium held-out windows (`N = 19..58`), Empirical Bayes shrinkage deliberately pulls calibrated weights back toward the fixed prior to avoid overfitting — so calibrated capture matches the fixed prior, and raw `LOC` or `Static AST` can tie or edge ahead on Top-20% capture alone.
- Where Usury earns its keep over `LOC` or static linters is **actionability at PR and refactor time**: pinpointing the exact worst function (`next:1218`, `from_low_args:117`, `tokens_to_regex:713`), flagging cross-boundary temporal coupling (`hiargs.rs <-> ban.rs`), measuring exact hunk-level rework, and warning about forgotten co-change partners in `usury diff` and MCP agent workflows.

<details>
<summary>Preview: Usury offline report on pallets/flask (Python)</summary>

![Usury offline HTML ledger report on pallets/flask](docs/assets/report-flask.png)

</details>

---

## Features

- **`usury analyze <repo>`**: runs rolling out-of-sample self-audit against 5 baselines with 95% bootstrap CIs, pinpoints the exact worst function and line (`fn:line`), flags cross-boundary temporal coupling, and supports `--half-life-days`.
- **`usury analyze <repo> --html report.html`**: exports a single **100% offline HTML ledger report** (zero CDN links, dark default + light mode) with baseline comparison bars, Priority Ledger cards with 4-pillar mini-bars and tailored advice, collision-free Risk Quadrants, Temporal Coupling network, an interactive orthographic **3D CodeCity** with cross-boundary coupling arcs, searchable module table with `Src / Interfaces` filtering, and click-to-inspect exact score math.
- **`usury analyze <repo> --github owner/repo`**: optionally ingests merged PR review friction (`CHANGES_REQUESTED` + review threads via GitHub GraphQL with 24h local cache) with strict `T2` vs. `T3` timestamp windowing so PR friction never leaks across rolling splits.
- **`usury diff <repo> --base main --head HEAD`**: PR / branch companion reporting touched hotspots, rename-aware `max_func_cognitive` AST deltas, public contract changes (`interface` files), and **forgotten temporal co-change partners** (`--format markdown` for GitHub Actions PR comments, `--fail-on-regression` for optional CI gating).
- **`usury backtest <repo>`**: full rolling out-of-sample audit table.
- **`src` vs. `interfaces` awareness**: detects pure contract/stub files (`.d.ts`, `.pyi`, TypeScript interfaces/types, Rust pure traits/types, Go pure interfaces, Python `Protocol`/`ABC`/typing modules, plus explicit `.usury.toml` `interfaces` globs) so zero-complexity contracts do not distort `src` complexity percentiles and unstable public contracts get dedicated instability scoring and diagnostics.
- **`.usury.toml`**: ignore generated files (across both snapshot and backtest), tag `interfaces`, and tag `essential_modules` (e.g. `payments`, `auth`) whose strict review rigor is *essential domain risk*, not accidental debt.

---

## Architecture

```text
+----------------------------------------------------------------------+
| Rust Core (usury._core via PyO3 abi3-py310, GIL released)            |
|  |-- git/parser.rs   Single-pass git log -p -U0 + dynamic pathspecs  |
|  |-- git/rework.rs   Exact hunk-level line-interval rework tracker   |
|  |-- git/metrics.rs  Time-decayed churn, rework, cross-boundary coup |
|  +-- ast/            Parallel tree-sitter + rayon                    |
|      |-- LanguageSpec trait: Python, Rust, TS/TSX, JS/JSX, Go        |
|      |-- Worst-function pinpointing (name + 1-based start line)      |
|      +-- git cat-file --batch historical AST snapshots (T1, T1+T2)   |
+----------------------------------+-----------------------------------+
                                   | coarse-grained PyO3 structs
                                   v
+----------------------------------------------------------------------+
| Python Layer (usury)                                                 |
|  |-- pipeline.py         Pure orchestration (core + config + cov + PR) |
|  |-- calibration.py      Rolling T1->T2->T3 OOS, baselines, 95% CIs  |
|  |-- coverage.py         Optional LCOV + Cobertura XML HEAD overlay  |
|  |-- agent_output.py     JSON/JSONL, context pack, Canon verification|
|  |-- mcp_server.py       Zero-dep stdio JSON-RPC 2.0 MCP server      |
|  |-- github_evidence.py  Optional GraphQL PR review friction + cache |
|  |-- diff.py             PR impact, AST deltas, forgotten co-changes |
|  |-- report_html.py      Offline HTML assembler (`assets/` CSS/JS)   |
|  +-- cli.py              Thin Typer + Rich terminal adapter          |
+----------------------------------------------------------------------+
```

### Supported Languages (AST)
- **Python** (`.py`)
- **Rust** (`.rs`)
- **TypeScript / TSX** (`.ts`, `.mts`, `.cts`, `.tsx`)
- **JavaScript / JSX** (`.js`, `.jsx`, `.mjs`, `.cjs`)
- **Go** (`.go`)

*(Adding a new language only requires implementing `LanguageSpec` under `rust/src/ast/` and adding it to `ALL_SPECS`; both AST extraction and git pathspecs pick it up automatically.)*

---

## Installation & Quickstart

### From source (Rust + Python 3.10+)

```bash
git clone https://github.com/ismiowo/usury.git
cd usury

uv sync --frozen --extra dev --no-install-project --no-build

# Run native Rust tests
cargo test

# Build native Rust extension (release mode)
uv run --no-sync maturin develop --release

# Run Python test suite
uv run --no-sync pytest -v
```

### Commands

```bash
# 1. Analyze any local repository + export offline interactive HTML report
usury analyze path/to/repo --html report.html

# 2. Cross-reference hotspots with HEAD test coverage (LCOV or Cobertura XML)
usury analyze path/to/repo --coverage coverage/lcov.info --html report.html

# 3. Tune recency decay (default: 180-day half-life; pass 0 to disable)
usury analyze path/to/repo --half-life-days 365

# 4. Enrich calibration with real GitHub PR review friction (set GITHUB_TOKEN for GraphQL)
usury analyze path/to/repo --github owner/repo --max-prs 150

# 5. Inspect a PR / branch diff (terminal table or GitHub Actions Markdown)
usury diff path/to/repo --base main --head HEAD
usury diff path/to/repo --base main --head HEAD --coverage coverage.xml --format markdown

# 6. Audit Usury's rolling out-of-sample accuracy against all baselines
usury backtest path/to/repo

# 7. Run reproducible speed and rolling-OOS benchmarks across repos
python scripts/bench.py path/to/repo1 path/to/repo2
```

### Optional `.usury.toml`

Place `.usury.toml` at your repository root:

```toml
ignore = ["**/generated/**", "migrations/**"]
essential_modules = ["src/payments/**", "src/auth/**"]
interfaces = ["**/ports/**", "**/interfaces/**", "**/types/**"]
hotspot_score_threshold = 0.75
min_missing_coupling_conf = 0.45
low_coverage_threshold = 0.50
```

### GitHub Actions PR Comments & Releases

- Copy [`examples/usury-pr-comment.yml`](examples/usury-pr-comment.yml) into `.github/workflows/` to automatically post and update a single sticky PR impact table on every Pull Request.
- `.github/workflows/release.yml` builds multi-platform `abi3` wheels on `v*` tags and supports optional PyPI Trusted Publishing (set repository variable `PUBLISH_PYPI=true` after registering the publisher on PyPI).

### AI Coding Agents, MCP Server & Canon Integration

Usury ships a zero-dependency **stdio JSON-RPC 2.0 MCP server** (`usury mcp`) exposing `usury_analyze`, `usury_diff`, `usury_query`, `usury_suggest_remediation`, and `usury_context_pack`. Add it to `mcp_config.json` right alongside [Canon](https://github.com/ismiowo/Canon):

```json
{
  "mcpServers": {
    "usury": {
      "command": "usury",
      "args": ["mcp"]
    }
  }
}
```

Structured CLI modes for scripts and closed-loop verification:

```bash
# Machine-readable JSON / JSONL with confidence intervals and baselines
usury analyze path/to/repo --format agent --focus hotspots
usury analyze path/to/repo --format jsonl

# Exact 4-pillar math + history for a file or function
usury query path/to/repo src/core.py

# Compact Debt Context Pack for agent prompts or Canon (`learned:debt:*` facts)
usury context path/to/repo --format markdown
usury context path/to/repo --format canon

# Closed-loop diff verdict (`improved` | `neutral` | `regressed`) + Canon assertion payloads
usury diff path/to/repo --base main --head HEAD --format agent
```

To respect Canon's HMAC authority boundary, Usury never writes directly to `.canon/events.jsonl` or reads `~/.canon/secret.key`; instead it emits deterministic `canon_assert_fact` payloads under `learned:debt:*` (supported out-of-the-box by Canon's `canon_policy.yaml`).

---

## License

MIT — see [LICENSE](LICENSE).
