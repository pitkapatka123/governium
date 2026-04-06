"""
FIDIC regression wall.

Scans the entire source tree under ``claude_architect_lab/`` for any
occurrence of the word FIDIC / ФИДИК and fails the build if one is found.
This is the automated guard against accidentally reintroducing FIDIC
branding, copy, or hardcoded content into the product.

RULES:
  - User-typed runtime queries are irrelevant to this test — they are not in
    source files. If a customer types "FIDIC Sub-Clause 20.1" at runtime, that
    is their speech, not ours. This test only inspects files on disk.
  - Cached external-API results (DynamoDB) are also out of scope — they are
    storage, not source code.
  - The product can still search FOR FIDIC content in public legal databases
    at runtime (nominative fair use). That logic lives in the external search
    layer and uses the user's own query as the search term. No FIDIC string
    needs to appear in any file in this repo.

SCOPE LIMITATION:
  This wall scans ONLY the ``claude_architect_lab/`` subtree. The sibling
  ``infrastructure/governium-infra/`` Terraform tree is NOT covered. That
  tree still contains ``fidic_agent`` references in ``modules/ecr/main.tf``
  and ``modules/ecr/outputs.tf`` that will be cleaned up in Phase B of the
  de-FIDIC rebrand (package rename + Terraform resource rename). When the
  infra tree becomes a git repo and is wired into CI, the wall's REPO_ROOT
  must be lifted or a sibling wall must be added in that repo.

EXCLUDED PATHS:
  - this test file itself
  - tarballs/ (historical snapshots, out of scope for legal review)
  - .git, __pycache__, .pytest_cache, .terraform, .venv, venv, node_modules
  - vector_store/, local_data/, dist/, build/
  - any .pyc, .pyo, .so, binary artifacts

DETECTION APPROACH:
  We match the literal Latin token FIDIC and the Cyrillic token ФИДИК as
  plain case-insensitive substrings. When a hit is found we look at the
  surrounding characters to decide whether it is a brand/content leak or
  a legitimate internal reference to the ``fidic_agent`` Python package
  (which is Phase-B territory and must not trip this wall prematurely).

  NOTE: we explicitly do NOT use regex word boundaries (``\\b``) or
  negative lookarounds against ``\\w``. Those approaches fail on source-
  level escape sequences like ``"\\nFIDIC..."`` because the character
  before ``F`` in the source bytes is the literal letter ``n``, which is
  a word character. A previous version of this wall had that bug and
  silently let ``fidic_agent/handler.py:196`` leak a FIDIC banner through
  all of Phase A.

If this test fails, the offending line is printed. Either remove the string
or, if the reference is legitimately required (extremely rare), add the file
to the ALLOWLIST below with a justification comment.
"""
import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Latin and Cyrillic brand tokens. We keep these as literal strings (not a
# regex) so the detection logic is dead-simple and has no edge cases around
# escape sequences, word boundaries, or Unicode category confusion.
_LATIN_TOKEN = "fidic"
_CYRILLIC_TOKEN = "фидик"

# Internal Python package name that legitimately contains the Latin token.
# Any match that is part of this exact identifier is ignored — the package
# rename is handled by Phase B, not Phase A. There is no Cyrillic
# equivalent.
_PACKAGE_NAME = "fidic_agent"

_EXCLUDED_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".terraform",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "dist",
    "build",
    "vector_store",
    "local_data",
    "tarballs",  # historical snapshots — out of scope
    ".snyk_cache",
}

_EXCLUDED_FILE_SUFFIXES = {
    ".pyc", ".pyo", ".so", ".dll", ".exe", ".bin",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg",
    ".pdf", ".zip", ".tar", ".gz", ".tgz", ".7z",
    ".woff", ".woff2", ".ttf", ".eot",
    ".lock", ".lockb",
}

# Files that are allowed to mention FIDIC for a DOCUMENTED reason.
# Format: {relative_path: "justification"}.
# Keep this map EMPTY if at all possible. Every entry is a legal risk.
_ALLOWLIST: dict[str, str] = {
    # These test files legitimately contain the word FIDIC because their
    # purpose is to assert the absence of FIDIC references in runtime
    # artifacts (assembled system prompt, generated notice output, etc.).
    # Removing the literal word from these tests would make the assertions
    # harder to read without any legal-risk benefit — the tests do not
    # ship to customers and never reach any user-facing surface.
    "tests/test_system_prompt.py": (
        "asserts absence of FIDIC in the runtime-assembled system prompt"
    ),
    "tests/test_notice.py": (
        "asserts absence of FIDIC default in generate_notice() output"
    ),
    # agent.py contains "fidic" / "фидик" strings inside _KEYWORDS_EN /
    # _KEYWORDS_BG. These are INTERNAL detection keywords used by the
    # zero-search hard block (_is_greeting guard). Removing them would
    # weaken the DEC-019 defense-in-depth — a user typing just "fidic"
    # would otherwise be classified as a greeting and bypass the block.
    # The keywords never appear in any user-facing output.
    "fidic_agent/agent.py": (
        "internal detection keywords used by the zero-search hard block; "
        "removing them would weaken DEC-019 defense-in-depth"
    ),
    # Defensive negative assertion: asserts the agent fallback message
    # does NOT contain "Silver Book" or similar. The test literal is the
    # forbidden-string fixture itself.
    "tests/test_agent_guards.py": (
        "defensive assertion that brand/book names never appear in "
        "fallback messages; the literal is the test fixture"
    ),
}


def _is_package_reference(line: str, start: int) -> bool:
    """
    Return True if a FIDIC match at position ``start`` in ``line`` is part
    of the ``fidic_agent`` Python package identifier (e.g. an import line
    or a path string). Package references are intentionally allowed in
    Phase A and will be fixed by the Phase B package rename.

    We check the character slice [start : start + len(_PACKAGE_NAME)] on
    the lowered line and compare to _PACKAGE_NAME. If it matches, this
    occurrence is the package name and is skipped.
    """
    segment = line.lower()[start : start + len(_PACKAGE_NAME)]
    return segment == _PACKAGE_NAME


def _iter_files():
    """Yield all files under REPO_ROOT that should be scanned."""
    this_file = Path(__file__).resolve()
    for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
        # Prune excluded directories in-place so os.walk does not descend into them
        dirnames[:] = [d for d in dirnames if d not in _EXCLUDED_DIRS]
        for filename in filenames:
            path = Path(dirpath) / filename
            if path.resolve() == this_file:
                continue
            if path.suffix.lower() in _EXCLUDED_FILE_SUFFIXES:
                continue
            yield path


def _scan_line(line: str) -> bool:
    """
    Return True if ``line`` contains a non-package FIDIC or ФИДИК hit.

    Approach: lowercase the line, scan for the Latin token at every
    occurrence, and for each occurrence check whether it is part of the
    ``fidic_agent`` package identifier (skip) or a brand/content leak
    (hit). Then independently scan for the Cyrillic token — there is no
    Cyrillic package to exempt.
    """
    lower = line.lower()

    # Latin: walk every occurrence and check whether it is the package name
    start = 0
    while True:
        idx = lower.find(_LATIN_TOKEN, start)
        if idx == -1:
            break
        if not _is_package_reference(lower, idx):
            return True
        start = idx + 1  # continue past this occurrence

    # Cyrillic: any occurrence is a hit (no Cyrillic package to exempt)
    if _CYRILLIC_TOKEN in lower:
        return True

    return False


def _scan_file(path: Path) -> list[tuple[int, str]]:
    """Return a list of (line_number, line_text) for every hit in the file."""
    try:
        with path.open("r", encoding="utf-8", errors="strict") as f:
            lines = f.readlines()
    except (OSError, UnicodeDecodeError):
        # Binary or unreadable file — skip silently. Not a compliance concern.
        return []
    hits = []
    for i, line in enumerate(lines, start=1):
        if _scan_line(line):
            hits.append((i, line.rstrip()))
    return hits


def test_no_fidic_reference_in_repo():
    """
    The product must not ship any FIDIC reference in its source tree.

    This is the automated wall. See module docstring for scope and rationale.
    """
    offenders = []
    for path in _iter_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in _ALLOWLIST:
            continue
        hits = _scan_file(path)
        if hits:
            for line_no, text in hits:
                offenders.append(f"{rel}:{line_no}: {text[:160]}")

    if offenders:
        joined = "\n".join(offenders)
        raise AssertionError(
            f"FIDIC references found in {len(offenders)} location(s). "
            f"Remove them or add to _ALLOWLIST with justification.\n\n{joined}"
        )
