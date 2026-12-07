from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from usury import __version__
from usury.agent_output import (
    FocusMode,
    build_context_pack,
    query_target,
    serialize_analysis_agent,
    suggest_remediation,
    verify_diff_change,
)
from usury.pipeline import AnalysisOptions, AnalysisResult, run_analysis, run_diff

MCP_PROTOCOL_VERSION = "2024-11-05"
CACHE_TTL_SECS = 30.0

_COMMON_ANALYSIS_PROPS: dict[str, Any] = {
    "max_commits": {
        "type": "integer",
        "description": "Git history window in commits (default 2500).",
    },
    "min_commits": {
        "type": "integer",
        "description": "Minimum commits required for a file to be ranked (default 3).",
    },
    "half_life_days": {
        "type": "number",
        "description": "Exponential decay half-life in days (default 180; 0 disables).",
    },
    "include_tests": {
        "type": "boolean",
        "description": "Include test files in analysis and coupling (default false).",
    },
    "coverage_path": {
        "type": "string",
        "description": "Optional path to LCOV (lcov.info) or Cobertura XML (coverage.xml).",
    },
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "usury_analyze",
        "description": (
            "Run evidence-calibrated, rolling out-of-sample technical debt analysis on a local Git "
            "repository. Returns ranked hotspots, 4-pillar math, confidence intervals, baselines, "
            "coupling pairs, and optional HEAD test coverage blind hotspots."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {
                    "type": "string",
                    "description": "Absolute or relative path to the Git repository root.",
                },
                "focus": {
                    "type": "string",
                    "enum": ["all", "hotspots", "coupling", "rework"],
                    "description": "Ranking lens: all/hotspots (calibrated risk), coupling (cross-boundary), or rework (14d hunk churn).",
                },
                "top": {
                    "type": "integer",
                    "description": "Maximum hotspots to return (default 10).",
                },
                **_COMMON_ANALYSIS_PROPS,
            },
            "required": ["repo_path"],
        },
    },
    {
        "name": "usury_diff",
        "description": (
            "Closed-loop diff verification: evaluates touched hotspots, rename-aware AST complexity "
            "deltas (including complexity introduced in newly created files), contract changes, "
            "blind hotspots, and forgotten temporal co-change partners. "
            "Emits a deterministic verdict (improved/neutral/regressed) plus Canon-compatible event payloads."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {
                    "type": "string",
                    "description": "Path to the Git repository root.",
                },
                "base": {
                    "type": "string",
                    "description": "Base git ref to compare against (default HEAD~1).",
                },
                "head": {
                    "type": "string",
                    "description": "Target git ref; omit to evaluate the current working tree.",
                },
                **_COMMON_ANALYSIS_PROPS,
            },
            "required": ["repo_path"],
        },
    },
    {
        "name": "usury_query",
        "description": (
            "Query exact 4-pillar score math, historical churn/fixes/rework, coverage, and coupled "
            "partners for a specific file path (exact or suffix) or a file's single worst function name."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {
                    "type": "string",
                    "description": "Path to the Git repository root.",
                },
                "target": {
                    "type": "string",
                    "description": "File path (exact or suffix) or the file's worst function name to inspect.",
                },
                **_COMMON_ANALYSIS_PROPS,
            },
            "required": ["repo_path", "target"],
        },
    },
    {
        "name": "usury_suggest_remediation",
        "description": (
            "Generate a ranked, evidence-backed remediation plan for a hotspot identified by rank "
            "(e.g. '1' or '#1') or relative file path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {
                    "type": "string",
                    "description": "Path to the Git repository root.",
                },
                "hotspot": {
                    "type": "string",
                    "description": "Hotspot rank ('1', '#1') or relative file path.",
                },
                **_COMMON_ANALYSIS_PROPS,
            },
            "required": ["repo_path", "hotspot"],
        },
    },
    {
        "name": "usury_context_pack",
        "description": (
            "Produce a compact Debt Context Pack suitable for agent system prompts (format='markdown') "
            "or direct assertion into Canon memory via canon_assert_fact (format='canon')."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {
                    "type": "string",
                    "description": "Path to the Git repository root.",
                },
                "top": {
                    "type": "integer",
                    "description": "Number of top hotspots to include (default 5).",
                },
                "format": {
                    "type": "string",
                    "enum": ["markdown", "canon"],
                    "description": "Output format: 'markdown' brief or 'canon' assertion facts.",
                },
                **_COMMON_ANALYSIS_PROPS,
            },
            "required": ["repo_path"],
        },
    },
]


def _validate_repo_path(raw: str) -> Path:
    if not raw or "\x00" in raw:
        raise ValueError("Invalid repo_path: empty or contains null byte.")
    resolved = Path(raw).resolve()
    if not (resolved / ".git").exists():
        raise ValueError(f"Not a Git repository: {resolved}")
    return resolved


def _git_head_sha(repo_path: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


class UsuryMCPServer:
    """
    Zero-dependency stdio JSON-RPC 2.0 MCP server matching Canon's clean stdio architecture.
    Caches recent repo analyses keyed by (repo, HEAD sha, options) for 30s so follow-up
    usury_query / usury_suggest_remediation calls return in milliseconds.
    """

    def __init__(self, cache_ttl_secs: float = CACHE_TTL_SECS) -> None:
        self._cache_ttl = cache_ttl_secs
        self._cache: dict[tuple[object, ...], tuple[float, AnalysisResult]] = {}

    def _get_analysis(
        self,
        repo_path: Path,
        options: AnalysisOptions,
    ) -> AnalysisResult:
        head_sha = _git_head_sha(repo_path)
        cov_str = str(options.coverage_path) if options.coverage_path else ""
        key = (
            str(repo_path),
            head_sha,
            options.max_commits,
            options.min_commits,
            options.half_life_days,
            options.include_tests,
            cov_str,
            options.auto_coverage,
        )
        now = time.monotonic()
        cached = self._cache.get(key)
        if cached is not None and (now - cached[0]) <= self._cache_ttl:
            return cached[1]
        res = run_analysis(repo_path, options)
        # Keep memory bounded
        if len(self._cache) >= 16:
            oldest_key = min(self._cache, key=lambda k: self._cache[k][0])
            del self._cache[oldest_key]
        self._cache[key] = (now, res)
        return res

    def _opts_from_args(self, args: dict[str, Any]) -> AnalysisOptions:
        cov_raw = args.get("coverage_path")
        cov_path = Path(str(cov_raw)) if cov_raw else None
        return AnalysisOptions(
            max_commits=int(args.get("max_commits", 2500)),
            min_commits=int(args.get("min_commits", 3)),
            half_life_days=float(args.get("half_life_days", 180.0)),
            include_tests=bool(args.get("include_tests", False)),
            coverage_path=cov_path,
            auto_coverage=True,
        )

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}

        # JSON-RPC notifications have no id -> no response
        if req_id is None:
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "usury", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

        if method == "tools/call":
            return self._handle_tool_call(req_id, params)

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def _handle_tool_call(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        tool_name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return self._tool_error(req_id, "Tool arguments must be a JSON object.")

        try:
            repo_path = _validate_repo_path(str(args.get("repo_path") or ""))
            opts = self._opts_from_args(args)

            if tool_name == "usury_analyze":
                focus_raw = str(args.get("focus") or "all").lower()
                focus: FocusMode = (
                    focus_raw
                    if focus_raw in ("all", "hotspots", "coupling", "rework")
                    else "all"
                )
                top = max(1, min(100, int(args.get("top", 10))))
                res = self._get_analysis(repo_path, opts)
                out: Any = serialize_analysis_agent(res, top=top, focus=focus)
            elif tool_name == "usury_diff":
                base = str(args.get("base") or "HEAD~1")
                head_raw = args.get("head")
                head = str(head_raw) if head_raw else None
                res = self._get_analysis(repo_path, opts)
                pipe = run_diff(
                    repo_path,
                    base_ref=base,
                    head_ref=head,
                    options=opts,
                    analysis=res,
                )
                out = verify_diff_change(pipe)
            elif tool_name == "usury_query":
                target = str(args.get("target") or "").strip()
                if not target:
                    raise ValueError("Missing required parameter 'target'.")
                res = self._get_analysis(repo_path, opts)
                out = query_target(res, target)
            elif tool_name == "usury_suggest_remediation":
                hotspot = str(args.get("hotspot") or "").strip()
                if not hotspot:
                    raise ValueError("Missing required parameter 'hotspot'.")
                res = self._get_analysis(repo_path, opts)
                out = suggest_remediation(res, hotspot)
            elif tool_name == "usury_context_pack":
                top = max(1, min(25, int(args.get("top", 5))))
                fmt = "canon" if str(args.get("format") or "markdown").lower() == "canon" else "markdown"
                res = self._get_analysis(repo_path, opts)
                out = build_context_pack(res, top=top, mode=fmt)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                }

            text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, indent=2)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": False,
                },
            }
        except (ValueError, RuntimeError, OSError) as exc:
            return self._tool_error(req_id, str(exc))

    def _tool_error(self, req_id: Any, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps({"error": message})}],
                "isError": True,
            },
        }

    def serve_stdio(self) -> None:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                sys.stdout.write(json.dumps(err) + "\n")
                sys.stdout.flush()
                continue
            if not isinstance(msg, dict):
                continue
            resp = self.handle_message(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()


def main() -> None:
    UsuryMCPServer().serve_stdio()


if __name__ == "__main__":
    main()
