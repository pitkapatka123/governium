"""
FIDIC regression wall.

Scans the entire tracked source tree for any occurrence of the word FIDIC
(case-insensitive) and fails the build if one is found. This is the automated
guard against accidentally reintroducing FIDIC branding, copy, or hardcoded
content into the product.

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

EXCLUDED PATHS:
  - this test file itself
  - tarballs/ (historical snapshots, out of scope for legal review)
  - .git, __pycache__, .pytest_cache, .terraform, .venv, venv, node_modules
  - vector_store/, local_data/, dist/, build/
  - any .pyc, .pyo, .so, binary artifacts

If this test fails, the offending line is printed. Either remove the string
or, if the reference is legitimately required (extremely rare), add the file
to the ALLOWLIST below with a justification comment.
"""
import os
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Match FIDIC / F.I.D.I.C. in Latin script, and the Bulgarian transliteration
# ФИДИК in Cyrillic. Both must be caught — "фидик" would be just as risky as
# "FIDIC" in a Bulgarian document or comment. Case-insensitive.
# \b does not work reliably across the Latin/Cyrillic boundary in Python's
# default re, so we use a single alternation with explicit lookarounds that
# reject alphanumeric or underscore on either side.
_NONWORD = r"(?:^|(?<=[^\w]))"
_NONWORD_END = r"(?:$|(?=[^\w]))"
_FIDIC_RE = re.compile(
    _NONWORD
    + r"(?:F[\.\-_ ]?I[\.\-_ ]?D[\.\-_ ]?I[\.\-_ ]?C|Ф[\.\-_ ]?И[\.\-_ ]?Д[\.\-_ ]?И[\.\-_ ]?К)"
    + _NONWORD_END,
    re.IGNORECASE,
)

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
}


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


def _scan_file(path: Path) -> list[tuple[int, str]]:
    """Return a list of (line_number, line_text) for every FIDIC hit in the file."""
    try:
        with path.open("r", encoding="utf-8", errors="strict") as f:
            lines = f.readlines()
    except (OSError, UnicodeDecodeError):
        # Binary or unreadable file — skip silently. Not a compliance concern.
        return []
    hits = []
    for i, line in enumerate(lines, start=1):
        if _FIDIC_RE.search(line):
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
