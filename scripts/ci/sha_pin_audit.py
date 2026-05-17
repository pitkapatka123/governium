#!/usr/bin/env python3
"""SHA-pin audit for GitHub Actions workflow files.

Walks every ``*.yml`` / ``*.yaml`` file under the directory(ies) passed
on the command line and verifies that every ``uses:`` ref is pinned to a
40-character SHA digest, NOT to a floating tag like ``@v6`` or
``@main``.

Background: T142 Wave 1 (governium CI hardening). Reference Snyk pin
shape: ``snyk/actions/python-3.12@9adf32b1121593767fc3c057af55b55db032dc04``.
The canonical pin discipline is documented at
``.claude/rules/cicd.md`` §"Supply-chain hygiene".

Exemptions:
- Action ``./foo`` (local action paths) and ``docker://`` URIs are
  accepted as-is. Both are out of scope for SHA-pin discipline.

Exit codes:
- 0  → all refs are SHA-pinned
- 2  → at least one floating ref found (failure)
- 1  → script error (bad arg, etc.)

Usage:
    python3 scripts/ci/sha_pin_audit.py .github/workflows/
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# Match `uses:` lines, capturing whatever follows the `@`.
# Ignores leading whitespace and `- ` list markers.
_USES_LINE = re.compile(
    r"""
    ^                                 # start of line (multiline mode)
    \s*-?\s*                          # optional list marker / indentation
    uses:                             # the literal `uses:` directive
    \s+                               # at least one whitespace
    (?P<action>[^@\s]+)               # action path (no whitespace, no `@`)
    (?:@(?P<ref>[^\s#]+))?            # optional `@<ref>` (may be missing for local actions)
    """,
    re.VERBOSE | re.MULTILINE,
)

# A SHA digest is exactly 40 lowercase hex characters.
_SHA_DIGEST = re.compile(r"^[0-9a-f]{40}$")


class Finding:
    """A single unpinned `uses:` ref."""

    __slots__ = ("file", "line", "action", "ref", "reason")

    def __init__(
        self,
        file: Path,
        line: int,
        action: str,
        ref: str | None,
        reason: str,
    ) -> None:
        self.file = file
        self.line = line
        self.action = action
        self.ref = ref
        self.reason = reason

    def render(self) -> str:
        ref_text = self.ref if self.ref is not None else "<missing>"
        return f"{self.file}:{self.line}: " f"uses: {self.action}@{ref_text} — {self.reason}"


def _iter_workflow_files(root: Path) -> list[Path]:
    """Return every workflow yaml under ``root``, sorted for stable output.

    If ``root`` is a file, return [root].
    """
    if root.is_file():
        return [root]
    out: list[Path] = []
    for ext in ("*.yml", "*.yaml"):
        out.extend(root.rglob(ext))
    out.sort()
    return out


def _audit_file(path: Path) -> list[Finding]:
    findings: list[Finding] = []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        # A non-readable / non-UTF8 file shouldn't crash the audit. Surface
        # as a finding so the operator notices.
        return [Finding(path, 0, "<unreadable>", None, f"read error: {exc}")]

    for match in _USES_LINE.finditer(text):
        action = match.group("action") or ""
        ref = match.group("ref")
        # Resolve 1-based line number of the match.
        line = text.count("\n", 0, match.start()) + 1

        # Local action paths (./foo, ../foo) and docker URIs are out of scope.
        if action.startswith(("./", "../", "docker://")):
            continue

        if ref is None:
            findings.append(
                Finding(
                    path,
                    line,
                    action,
                    None,
                    "missing @<ref> — pin to a 40-char SHA digest",
                )
            )
            continue

        if not _SHA_DIGEST.match(ref):
            # Distinguish "looks like a tag" from "looks like a SHA but malformed".
            looks_like_short_sha = bool(re.match(r"^[0-9a-f]{7,39}$", ref))
            if looks_like_short_sha:
                reason = f"ref `{ref}` is a short SHA — pin to the full 40-char digest"
            else:
                reason = (
                    f"ref `{ref}` is a floating tag — pin to the 40-char SHA digest "
                    "and annotate `# pinned: <vX.Y.Z> (sha published <date>)`"
                )
            findings.append(Finding(path, line, action, ref, reason))

    return findings


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Audit GitHub Actions workflow `uses:` refs for SHA-pin " "discipline (T142 Wave 1)."
        )
    )
    parser.add_argument(
        "roots",
        metavar="PATH",
        nargs="+",
        help="Workflow file(s) or directory(ies) to scan.",
    )
    args = parser.parse_args(argv)

    all_findings: list[Finding] = []
    scanned = 0
    for raw_root in args.roots:
        root = Path(raw_root)
        if not root.exists():
            print(
                f"::error::sha_pin_audit: path does not exist: {root}",
                file=sys.stderr,
            )
            return 1
        for wf in _iter_workflow_files(root):
            scanned += 1
            all_findings.extend(_audit_file(wf))

    if all_findings:
        print(
            f"::error::SHA-pin audit failed: {len(all_findings)} "
            f"floating ref(s) across {scanned} workflow file(s)."
        )
        for f in all_findings:
            print(f"::error file={f.file},line={f.line}::{f.render()}")
        print(
            "::error::Fix by replacing each floating ref with a 40-char "
            "SHA digest. See .claude/rules/cicd.md §'Supply-chain hygiene'."
        )
        return 2

    print(
        f"SHA-pin audit OK: {scanned} workflow file(s) scanned, "
        f"all `uses:` refs are SHA-pinned."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
