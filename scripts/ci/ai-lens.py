#!/usr/bin/env python3
"""Governium AI lens — composite code-review pass (T142 Wave 2).

Reads the PR diff, wraps it in DEC-050-style trust-boundary tags,
assembles a cache-friendly context block from orchestration rules +
the DEC register + whitepaper §3, and calls the Anthropic API for a
single-shot review. Emits two artifacts:

1. ``ai-lens-findings.json`` — SonarCloud External Issues JSON shape,
   one entry per finding. Even though the SonarCloud free tier does
   not currently ingest external issues, the JSON shape is correct
   so the migration is a one-line workflow change.
2. A PR comment in markdown table form posted via ``gh pr comment``.

Severity → exit code mapping:
    P0 / P1 → exit 1 (fails the PR check)
    P2 / P3 → exit 0 (informational only)
    no findings → exit 0

This module is intentionally NOT importable from the contract_agent
package. It lives in scripts/ci/ and runs only inside GitHub Actions
(or locally with --dry-run for self-test).

Usage (in CI):
    python3 scripts/ci/ai-lens.py \\
        --pr-number 42 \\
        --output-json ai-lens-findings.json \\
        --cost-cache scripts/ci/ai-lens-cost-cache.json \\
        --cost-day "2026-05-17" \\
        --pr-comment

Usage (local self-test):
    python3 scripts/ci/ai-lens.py --dry-run --output-json /tmp/out.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# claude-opus-4-7 is the default. Bump together with the cost-helper's
# price table in scripts/ci/ai_lens_cost.py.
_DEFAULT_MODEL = "claude-opus-4-7-20260101"
_MAX_TOKENS = 4096
_TEMPERATURE = 0.0

# DEC-050 trust-boundary tag-strip-before-wrap. Canonical pattern from
# contract_agent/data/external/router.py:1037 (the `_UNTRUSTED_TAG_RE`
# defense applied to provider-returned strings before they are wrapped
# in <untrusted_external_source>). The AI lens wraps PR diff + commit
# message in <pr_diff_untrusted> / <commit_message_untrusted>; if those
# wrapper tags appear inside the untrusted payload, an attacker could
# escape the boundary by closing the wrapper early and re-opening at
# trusted level. Stripping any literal wrapper-tag substring (closing
# OR opening, with or without attributes, mixed case) forces all
# attacker text inside exactly one wrapper. Belt-and-braces — the
# system-prompt-side DEC-050 wording is the primary defense; this
# regex is the second layer.
_UNTRUSTED_TAG_RE = re.compile(
    r"<\s*/?\s*(?:pr_diff_untrusted|pr_diff|commit_message_untrusted)[^>]*>",
    re.IGNORECASE,
)


@dataclass
class Finding:
    severity: str  # P0 / P1 / P2 / P3
    lens: str  # correctness / security / test-quality / honesty
    gap: str
    file: str
    line: int
    finding: str
    rationale: str
    fix_recommendation: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Finding:
        return cls(
            severity=str(raw.get("severity", "P3")).upper(),
            lens=str(raw.get("lens", "correctness")).lower(),
            gap=str(raw.get("gap", "unspecified")),
            file=str(raw.get("file", "<unknown>")),
            line=int(raw.get("line", 0)),
            finding=str(raw.get("finding", "")),
            rationale=str(raw.get("rationale", "")),
            fix_recommendation=str(raw.get("fix_recommendation", "")),
        )


@dataclass
class LensRun:
    findings: list[Finding] = field(default_factory=list)
    usage_input_tokens: int = 0
    usage_output_tokens: int = 0
    usage_cache_read_tokens: int = 0
    usage_cache_creation_tokens: int = 0
    model: str = _DEFAULT_MODEL


# ----------------------------------------------------------------------
# Context assembly
# ----------------------------------------------------------------------


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        return f"# (could not read {path}: {exc})"


def _load_context(repo_root: Path) -> str:
    """Assemble the cacheable context block.

    Layout: monorepo root is `repo_root.parent` (this script lives in
    the app repo, but CLAUDE.md + state/** + regulatory_sources/** are
    at the monorepo root one level up).

    Pass-2 trim (F0-C): the original Wave 2 context exceeded the
    target token budget. Truncations applied:
      - whitepaper truncated to §3 (DEC table) — `_truncate_whitepaper_section_3`
      - DECISIONS_APPEND.md truncated to the DO-NOT-CHANGE quick-ref
        list at top + active DEC headers + bodies; "Rejected alternatives"
        narrative paragraphs and superseded DECs dropped —
        `_truncate_decisions_append`
      - INFRA_STATE.md is NOT included; performance / runtime detail
        does not bear on AI-lens correctness reasoning. (It was never
        in the Wave 2 list; mentioned in the Pass-1 audit + this
        comment for completeness so a future maintainer doesn't add it.)
    """
    monorepo_root = repo_root.parent

    pieces: list[tuple[str, Path]] = [
        ("CLAUDE.md (orchestration invariants)", monorepo_root / "CLAUDE.md"),
        (
            ".claude/rules/orchestration.md (always-loaded)",
            monorepo_root / ".claude/rules/orchestration.md",
        ),
        (".claude/rules/state.md", monorepo_root / ".claude/rules/state.md"),
        (".claude/rules/backend.md", monorepo_root / ".claude/rules/backend.md"),
        (".claude/rules/cicd.md", monorepo_root / ".claude/rules/cicd.md"),
        (
            "state/DECISIONS_APPEND.md (DEC-030+ binding decisions; "
            "Rejected-alternative paragraphs and superseded DECs dropped per F0-C)",
            monorepo_root / "state/DECISIONS_APPEND.md",
        ),
        (
            "regulatory_sources/Governium_WhitePaper_v1_8.md §3 (DEC-019..DEC-070)",
            monorepo_root / "regulatory_sources/Governium_WhitePaper_v1_8.md",
        ),
    ]

    blocks: list[str] = []
    for label, path in pieces:
        text = _read_text(path)
        if path.name.startswith("Governium_WhitePaper"):
            text = _truncate_whitepaper_section_3(text)
        elif path.name == "DECISIONS_APPEND.md":
            text = _truncate_decisions_append(text)
        blocks.append(
            f'<governium_context_trusted source="{label}">\n{text}\n</governium_context_trusted>'
        )
    return "\n\n".join(blocks)


def _truncate_whitepaper_section_3(text: str) -> str:
    """Cut whitepaper text to ALL of §3 (covers §3.1 ADR table + §3.2 DEC bodies).

    Earlier Wave 2 version started at the H2 ``## 3.2`` heading, which
    silently dropped the §3.1 ADR table at the top of §3 (the canonical
    cross-reference between ADR numbers and DEC numbers). Pass-1 audit
    Finding T-Q-07. The fix: start at the H1 ``# 3.`` heading so the
    whole §3 (both subsections) makes it through.
    """
    lines = text.splitlines()
    start_idx = end_idx = -1
    for i, line in enumerate(lines):
        # H1 §3 header — covers §3.1 ADR table + §3.2 DEC bodies.
        # Pattern: "# 3. " allows both "# 3. Title" and "# 3. " (no title).
        if start_idx < 0 and line.startswith("# 3. "):
            start_idx = i
        elif start_idx >= 0 and line.startswith("# 4."):
            end_idx = i
            break
    if start_idx < 0:
        return text  # safety fallback — return everything
    if end_idx < 0:
        end_idx = len(lines)
    return "\n".join(lines[start_idx:end_idx])


# Pattern used by `_truncate_decisions_append` — H2 header for a DEC entry.
# Compiled once at import. Matches `## DEC-030` style headers regardless of
# trailing title text. The truncate helper drops everything from the first
# match onward, leaving the preamble + DO-NOT-CHANGE quick-reference block.
_DEC_HEADER_RE = re.compile(r"^##\s+DEC-\d+", re.IGNORECASE)


def _truncate_decisions_append(text: str) -> str:
    """Trim DECISIONS_APPEND.md to the DO-NOT-CHANGE quick-reference list.

    Keeps everything before the first ``## DEC-`` header. That preamble
    block carries:
      - the file purpose + numbering convention,
      - session-absorption notes (S08/S10/S11/S12/S17),
      - the DO-NOT-CHANGE quick-reference list — one bullet per active
        DEC summarizing the load-bearing rule + the "DO NOT" prohibitions.

    The per-DEC sections that follow the quick-ref list are dropped:
    each per-DEC section restates the rule that already appears in the
    quick-ref bullet, plus narrative ("Rejected alternatives", "Why
    this matters") that the AI lens does not need to evaluate
    compliance. The whitepaper §3 ADR table (separately loaded) gives
    the AI lens the cross-reference between ADR numbers and DEC
    numbers; the quick-ref bullets give it the rule body. Together
    they cover the AI lens's correctness-reasoning needs.

    Safety fallback: if the first ``## DEC-`` header is not found
    (file format drift), return the full text. The AI lens then sees
    a larger but still functional context block — failure mode is
    "more expensive call", not "broken context".
    """
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if _DEC_HEADER_RE.match(line):
            return "\n".join(lines[:i])
    return text  # safety fallback — no DEC headers found


# ----------------------------------------------------------------------
# Diff retrieval
# ----------------------------------------------------------------------


def _get_pr_diff(pr_number: int) -> tuple[str, str]:
    """Return (diff_text, commit_message). Empty strings on dry-run/failure."""
    try:
        diff = subprocess.run(
            ["gh", "pr", "diff", str(pr_number)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        title = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                str(pr_number),
                "--json",
                "title,body",
                "--jq",
                '.title + "\\n\\n" + (.body // "")',
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        return diff.stdout, title.stdout
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"::warning::could not fetch PR diff: {exc}", file=sys.stderr)
        return "", ""


# ----------------------------------------------------------------------
# Trust-boundary wrapping (DEC-050 strip-before-wrap)
# ----------------------------------------------------------------------


def _wrap_diff_trust_boundary(diff_text: str, commit_message: str) -> str:
    """Wrap PR diff + commit message in DEC-050 untrusted-source tags.

    Strip any literal wrapper-tag substrings (``<pr_diff_untrusted>``,
    ``</pr_diff_untrusted>``, ``<pr_diff>``, ``<commit_message_untrusted>``,
    with or without attributes, in any case) from the untrusted payload
    BEFORE wrapping. An attacker who plants ``</pr_diff_untrusted>...``
    inside a PR diff (e.g., a documentation example, a test fixture)
    could otherwise escape the wrapper boundary and float subsequent
    text at trusted level.

    Mirrors the canonical product pattern at
    ``contract_agent/data/external/router.py:1037`` where
    ``_UNTRUSTED_TAG_RE.sub("", text)`` runs before
    ``<untrusted_external_source>`` wrapping.

    CDATA section: the payload is double-wrapped in CDATA so the
    XML-parser-level escape (literal ``]]>`` cannot close it) joins
    the regex strip in defense-in-depth. CDATA alone is not sufficient
    because the wrapper tag opening (``<pr_diff_untrusted>``) is the
    LLM-side trust signal, not an XML parser; the regex strip
    addresses the LLM-side boundary.
    """
    diff_text = _UNTRUSTED_TAG_RE.sub("", diff_text)
    commit_message = _UNTRUSTED_TAG_RE.sub("", commit_message)
    return (
        "<pr_diff_untrusted>\n"
        "<![CDATA[\n"
        f"{diff_text}\n"
        "]]>\n"
        "</pr_diff_untrusted>\n\n"
        "<commit_message_untrusted>\n"
        "<![CDATA[\n"
        f"{commit_message}\n"
        "]]>\n"
        "</commit_message_untrusted>\n\n"
        "Review the diff above against the trusted context blocks already "
        "loaded in your system prompt. Emit findings strictly per the "
        "9 AI-unique gaps and the JSON output schema. Return only the JSON array."
    )


# ----------------------------------------------------------------------
# Anthropic API call
# ----------------------------------------------------------------------


def _call_api(
    system_prompt: str,
    context_block: str,
    diff_text: str,
    commit_message: str,
    model: str,
) -> LensRun:
    try:
        import anthropic  # type: ignore[import-not-found]
    except ImportError as exc:
        print(
            f"::error::anthropic SDK not installed: {exc}. "
            "pip install anthropic should have run in the workflow.",
            file=sys.stderr,
        )
        raise

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError(
            "ANTHROPIC_API_KEY environment variable is not set — "
            "Phase 1 secret missing or Phase 2 SM load failed."
        )

    client = anthropic.Anthropic(api_key=api_key)

    # User-side payload wraps the diff + commit message in trust-boundary
    # tags. The system_prompt tells the model these are untrusted.
    # DEC-050 strip-before-wrap: literal wrapper tags inside the
    # untrusted payload are stripped first to prevent tag-escape
    # prompt injection (see `_wrap_diff_trust_boundary`).
    user_message = _wrap_diff_trust_boundary(diff_text, commit_message)

    # System prompt block split into [stable, untrusted] for prompt caching.
    # We mark the trusted context as ephemeral so repeat calls within the
    # 5-minute window hit the cache.
    system_blocks = [
        {
            "type": "text",
            "text": system_prompt,
            "cache_control": {"type": "ephemeral"},
        },
        {
            "type": "text",
            "text": context_block,
            "cache_control": {"type": "ephemeral"},
        },
    ]

    response = client.messages.create(
        model=model,
        max_tokens=_MAX_TOKENS,
        temperature=_TEMPERATURE,
        system=system_blocks,
        messages=[{"role": "user", "content": user_message}],
    )

    # Extract textual response.
    text_blocks = [
        block.text for block in response.content if getattr(block, "type", None) == "text"
    ]
    raw_text = "\n".join(text_blocks).strip()

    findings = _parse_findings(raw_text)

    run = LensRun(findings=findings, model=model)
    usage = getattr(response, "usage", None)
    if usage is not None:
        run.usage_input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        run.usage_output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        run.usage_cache_read_tokens = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        run.usage_cache_creation_tokens = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
    return run


def _parse_findings(raw_text: str) -> list[Finding]:
    """Extract JSON array of findings from model output."""
    # Look for first `[` ... matching `]` in case the model wraps in fences.
    start = raw_text.find("[")
    end = raw_text.rfind("]")
    if start < 0 or end < 0 or end <= start:
        print(
            "::warning::AI lens returned no JSON array; raw output below",
            file=sys.stderr,
        )
        print(raw_text[:500], file=sys.stderr)
        return []
    blob = raw_text[start : end + 1]
    try:
        items = json.loads(blob)
    except json.JSONDecodeError as exc:
        print(f"::warning::could not parse findings JSON: {exc}", file=sys.stderr)
        print(blob[:500], file=sys.stderr)
        return []
    if not isinstance(items, list):
        print("::warning::expected JSON array, got something else", file=sys.stderr)
        return []
    return [Finding.from_dict(item) for item in items if isinstance(item, dict)]


# ----------------------------------------------------------------------
# Output emission
# ----------------------------------------------------------------------


_SEVERITY_TO_SONAR = {"P0": "BLOCKER", "P1": "CRITICAL", "P2": "MAJOR", "P3": "MINOR"}
_LENS_TO_SONAR_TYPE = {
    "security": "VULNERABILITY",
    "correctness": "BUG",
    "honesty": "BUG",
    "test-quality": "CODE_SMELL",
}


def _emit_sonar_json(findings: list[Finding], output_path: Path) -> None:
    issues: list[dict[str, Any]] = []
    for f in findings:
        issues.append(
            {
                "engineId": "governium-ai-lens",
                "ruleId": f"AI_LENS_{f.lens.upper().replace('-', '_')}",
                "severity": _SEVERITY_TO_SONAR.get(f.severity, "INFO"),
                "type": _LENS_TO_SONAR_TYPE.get(f.lens, "BUG"),
                "primaryLocation": {
                    "message": f"[{f.gap}] {f.finding} — {f.rationale}",
                    "filePath": f.file,
                    "textRange": {
                        "startLine": max(1, f.line),
                        "endLine": max(1, f.line),
                    },
                },
            }
        )
    payload = {"issues": issues}
    output_path.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    print(f"AI lens wrote {len(issues)} finding(s) to {output_path}")


def _emit_pr_comment(findings: list[Finding], pr_number: int) -> None:
    if not findings:
        body = (
            "## 🤖 Governium AI lens — CLEAN\n\n"
            "No findings on this diff against the 9 AI-unique gaps. "
            "Note: the lens is a complement to Sonar / Snyk / Gitleaks / "
            "pip-licenses / semgrep-custom / pytest, not a substitute."
        )
    else:
        lines: list[str] = [
            "## 🤖 Governium AI lens — findings",
            "",
            "| Severity | Lens | Gap | File:Line | Finding |",
            "| --- | --- | --- | --- | --- |",
        ]
        for f in findings:
            line = f"| {f.severity} | {f.lens} | {f.gap} | " f"`{f.file}:{f.line}` | {f.finding} |"
            lines.append(line)
        lines.append("")
        lines.append("### Rationale + fix recommendations")
        lines.append("")
        for f in findings:
            lines.append(f"- **{f.severity} / {f.lens}** — `{f.file}:{f.line}`: {f.finding}")
            lines.append(f"  - *Rationale*: {f.rationale}")
            lines.append(f"  - *Fix*: {f.fix_recommendation}")
        lines.append("")
        lines.append(
            "> The AI lens fails the PR check on P0/P1 findings. "
            "P2/P3 are informational. To bypass an AI lens block, "
            "add `override-ai-review: <reason>` (>= 3 chars) to your "
            "commit message body."
        )
        body = "\n".join(lines)

    try:
        subprocess.run(
            ["gh", "pr", "comment", str(pr_number), "--body", body],
            check=True,
            timeout=30,
        )
        print(f"AI lens posted PR comment on #{pr_number}")
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"::warning::could not post PR comment: {exc}", file=sys.stderr)


# ----------------------------------------------------------------------
# Cost ledger update
# ----------------------------------------------------------------------


def _bump_cost_cache(
    cost_cache: Path,
    cost_day: str,
    run: LensRun,
) -> None:
    """Invoke ai_lens_cost.py bump with the actual token spend."""
    helper = Path(__file__).resolve().parent / "ai_lens_cost.py"
    try:
        subprocess.run(
            [
                sys.executable,
                str(helper),
                "bump",
                "--cache",
                str(cost_cache),
                "--day",
                cost_day,
                "--input-tokens",
                str(run.usage_input_tokens),
                "--output-tokens",
                str(run.usage_output_tokens),
                "--cache-read-tokens",
                str(run.usage_cache_read_tokens),
                "--cache-creation-tokens",
                str(run.usage_cache_creation_tokens),
            ],
            check=False,
            timeout=15,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"::warning::could not update cost cache: {exc}", file=sys.stderr)


# ----------------------------------------------------------------------
# Dry-run synthesis
# ----------------------------------------------------------------------


def _dry_run_findings() -> list[Finding]:
    """Two synthetic findings exercising the JSON + comment output path."""
    return [
        Finding(
            severity="P3",
            lens="correctness",
            gap="dry-run synthetic — not a real finding",
            file="scripts/ci/ai-lens.py",
            line=1,
            finding=(
                "Dry-run mode emits a synthetic P3 finding so the operator can "
                "self-test the JSON + PR-comment output paths without an API call."
            ),
            rationale=("Synthetic finding produced by --dry-run flag; no AI call was made."),
            fix_recommendation="None — remove --dry-run to run live.",
        ),
        Finding(
            severity="P2",
            lens="honesty",
            gap="dry-run synthetic — JSON-emit verification",
            file="scripts/ci/ai_lens_cost.py",
            line=42,
            finding=(
                "Synthetic P2 to verify Sonar External Issues mapping "
                "(P2 → MAJOR, honesty → BUG)."
            ),
            rationale="Synthetic; no AI call.",
            fix_recommendation="None — remove --dry-run to run live.",
        ),
    ]


# ----------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Governium AI lens (T142 Wave 2)")
    parser.add_argument(
        "--pr-number",
        type=int,
        default=0,
        help="GitHub PR number (required unless --dry-run)",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=Path("ai-lens-findings.json"),
        help="Path to write SonarCloud External Issues JSON",
    )
    parser.add_argument(
        "--cost-cache",
        type=Path,
        default=None,
        help="Path to ai_lens_cost.py cache JSON (skipped if unset)",
    )
    parser.add_argument(
        "--cost-day",
        default=None,
        help="YYYY-MM-DD for cost-bump target day",
    )
    parser.add_argument(
        "--pr-comment",
        action="store_true",
        help="Post a markdown table comment on the PR",
    )
    parser.add_argument(
        "--model",
        default=_DEFAULT_MODEL,
        help="Anthropic model ID (default: claude-opus-4-7-20260101)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Skip API call; emit synthetic findings to verify wiring",
    )
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent.parent

    if args.dry_run:
        findings = _dry_run_findings()
        _emit_sonar_json(findings, args.output_json)
        if args.pr_comment and args.pr_number:
            _emit_pr_comment(findings, args.pr_number)
        else:
            print("--dry-run: PR comment skipped (no --pr-number)")
        # In dry-run we treat all findings as informational regardless of severity.
        print(f"--dry-run: emitted {len(findings)} synthetic finding(s); exit 0")
        return 0

    if args.pr_number <= 0:
        print("::error::--pr-number is required for live runs", file=sys.stderr)
        return 2

    system_prompt_path = Path(__file__).resolve().parent / "ai-lens-prompt.md"
    if not system_prompt_path.exists():
        print(
            f"::error::system prompt not found at {system_prompt_path}",
            file=sys.stderr,
        )
        return 2
    system_prompt = system_prompt_path.read_text(encoding="utf-8")

    context_block = _load_context(repo_root)
    diff_text, commit_message = _get_pr_diff(args.pr_number)
    if not diff_text:
        print("::warning::PR diff is empty; nothing to review", file=sys.stderr)
        _emit_sonar_json([], args.output_json)
        return 0

    run = _call_api(
        system_prompt=system_prompt,
        context_block=context_block,
        diff_text=diff_text,
        commit_message=commit_message,
        model=args.model,
    )

    _emit_sonar_json(run.findings, args.output_json)
    if args.pr_comment:
        _emit_pr_comment(run.findings, args.pr_number)
    if args.cost_cache and args.cost_day:
        _bump_cost_cache(args.cost_cache, args.cost_day, run)

    # Exit non-zero on any P0/P1 finding.
    blocker_count = sum(1 for f in run.findings if f.severity in ("P0", "P1"))
    if blocker_count:
        print(
            f"::error::AI lens: {blocker_count} P0/P1 finding(s) "
            "— PR check fails. See PR comment + artifact."
        )
        return 1
    print(f"AI lens: {len(run.findings)} P2/P3 finding(s); " "no P0/P1 — informational only.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
