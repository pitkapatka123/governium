#!/usr/bin/env python3
"""Deterministic red-team dossier generator (GOV-84).

Run by the red-team gate from the repo root of the CHECKED-OUT AGENT BRANCH,
but executed from a TRUSTED copy (the workflow fetches this script via
`git show origin/dev:` — never from the audited branch, which could rewrite
it). Trusted inputs (the DEC index) are likewise read via `git show
origin/dev:`; the diff and touched files come from the branch because they
ARE the audit subject.

Purpose: a guaranteed FLOOR of context for the Opus auditor — the files,
imports, security-helper call sites, and DEC rules adjacent to the diff —
so that "didn't think to look" is structurally impossible. It is a floor,
not a ceiling: the auditor keeps its own Read/Grep/Glob for everything else.

Output: markdown on stdout. No LLM, no network, no side effects.
"""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import sys
from pathlib import Path

# Overridable for local testing only; the workflow always uses origin/dev.
BASE = os.environ.get("REDTEAM_BASE", "origin/dev")

# Deterministic pattern for "security-relevant" lines. Deliberately broad;
# the auditor adjudicates, this only guarantees the lines get SEEN.
SEC_PAT = re.compile(
    r"hash_filename|scrub|redact|sanitiz|_SAFE_|validate|hmac|allowlist"
    r"|killswitch|kill_switch|erasure|logger\.|logging\.|extra=|put_metric",
    re.IGNORECASE,
)

MAX_SEC_LINES = 250
MAX_IMPORT_LINES = 40
MAX_SIBLINGS = 40


def sh(*args: str) -> str:
    return subprocess.run(args, capture_output=True, text=True).stdout


def touched_files() -> list[str]:
    # -z (NUL-delimited) so non-ASCII paths arrive unquoted — git's default
    # C-quoting would make Path(f).exists() fail and silently drop the file
    # from the guaranteed floor.
    out = sh("git", "diff", "--name-only", "-z", f"{BASE}...HEAD")
    return [f for f in out.split("\0") if f.strip()]


def local_module_path(mod: str) -> Path | None:
    cand = Path(mod.replace(".", "/") + ".py")
    if cand.exists():
        return cand
    pkg = Path(mod.replace(".", "/")) / "__init__.py"
    return pkg if pkg.exists() else None


def main() -> int:
    touched = touched_files()
    out: list[str] = [
        "# Red-team dossier (deterministically generated)",
        "",
        "This is a guaranteed FLOOR: read everything listed here before",
        "adjudicating. It is not a ceiling — keep reading beyond it as needed.",
        "",
        "## Diff summary",
        "",
        "```",
        sh("git", "diff", "--stat", f"{BASE}...HEAD").rstrip(),
        "```",
    ]

    imports: dict[str, list[str]] = {}
    neighbors: set[str] = set()
    for f in touched:
        p = Path(f)
        if not p.exists():  # deleted files still matter but can't be read
            continue
        if p.suffix == ".py":
            src = p.read_text(errors="replace")
            imp = [l for l in src.splitlines() if re.match(r"\s*(import |from )", l)]
            imports[f] = imp[:MAX_IMPORT_LINES]
            for l in imp:
                m = re.match(r"\s*from\s+([\w\.]+)\s+import", l) or re.match(
                    r"\s*import\s+([\w\.]+)", l
                )
                if m:
                    lp = local_module_path(m.group(1))
                    if lp:
                        neighbors.add(str(lp))
        if p.parent != Path("."):
            sibs = sorted(str(s) for s in p.parent.glob("*.py"))[:MAX_SIBLINGS]
            neighbors.update(sibs)

    out += ["", "## Imports of touched files", ""]
    if imports:
        for f, imp in imports.items():
            out += [f"### {f}", "```"] + imp + ["```"]
    else:
        out.append("(no python files touched)")

    out += [
        "",
        "## Security-relevant call sites in touched files and their local neighbors",
        "",
        "Pattern-matched deterministically (helpers, validation, logging sinks).",
        "READ the surrounding code of each hit before adjudicating any related",
        "enumeration item.",
        "",
        "```",
    ]
    hits: list[str] = []
    for f in sorted(set(touched) | neighbors):
        p = Path(f)
        if not p.exists() or p.suffix != ".py":
            continue
        for i, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
            if SEC_PAT.search(line):
                hits.append(f"{f}:{i}: {line.strip()[:160]}")
            if len(hits) >= MAX_SEC_LINES:
                break
        if len(hits) >= MAX_SEC_LINES:
            hits.append(f"(truncated at {MAX_SEC_LINES} lines)")
            break
    out += (hits or ["(no matches)"]) + ["```"]

    dec_index = sh("git", "show", f"{BASE}:docs/DEC-INDEX.md")
    out += ["", "## DEC rules matching the touched paths (trusted index, origin/dev)", ""]
    if dec_index.strip():
        rows = [l for l in dec_index.splitlines() if re.match(r"^(DEC-|ENG-|I\d|HR-|CONV-)", l)]
        matched: list[str] = []
        for row in rows:
            parts = [c.strip() for c in row.split("|")]
            if len(parts) < 3:
                continue
            globs = [g.strip() for g in parts[1].split(",") if g.strip()]
            for f in touched:
                if any(
                    fnmatch.fnmatch(f, g) or g.rstrip("/*") in f for g in globs
                ):
                    matched.append(row)
                    break
        out += matched or ["(no rows matched — the full index below still applies)"]
        out += ["", "## Full DEC index (trusted, origin/dev)", "", "```",
                dec_index.rstrip(), "```"]
    else:
        out.append("(docs/DEC-INDEX.md not found on origin/dev)")

    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
