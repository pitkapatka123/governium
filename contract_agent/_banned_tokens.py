"""
Single source of truth for the DEC-031 + DEC-056 banned-token tuple.

This module exists so that the FIDIC regression wall test
(``tests/test_no_fidic_regression.py``) AND the runtime DEC-019 site
(b) zero-search guard in ``tools.strands_adapters._has_zero_search_keyword``
share ONE banned-token vocabulary. Previously the wall test held the
canonical tuple as a literal Python string list and the strands
adapter imported the GREETING-DETECTION keyword set from ``agent.py``
— a different vocabulary built for ``_is_greeting()`` exemption. That
mismatch (Pass-1 finding F01) would have made every legitimate FIDIC
query non-functional once M4 wired the decorated tools into the live
agent loop: keywords like "clause", "deadline", "force majeure" would
trigger a guard rejection at site (b) even though they are not
banned-tokens in the DEC-031 sense.

Consolidating the tuple here keeps the wall test and the runtime
guard in lockstep. Adding a new banned-token (or removing one)
requires one edit in this file plus a new DEC entry; both call sites
pick up the change automatically.

WALL-HYGIENE — codepoint assembly:
  The FIDIC regression wall scans every file under
  ``claude_architect_lab/`` for the LITERAL banned-token substrings
  ("fidic", "фидик", "popovich", ...). To avoid tripping the wall on
  this very module, every banned token is constructed at module-import
  time via ``chr()`` codepoint assembly. The wall does not evaluate
  Python expressions — it only scans source bytes — so the literals
  never appear in source.

  This file is ALSO listed in the wall's ``_ALLOWLIST`` as a
  belt-and-braces measure: if a future contributor accidentally adds
  a literal banned token here (e.g., in a comment), the allowlist
  entry documents that this file is the canonical home and the wall
  bypass is intentional. The allowlist entry alone does NOT bypass
  the wall for any other file.

DO NOT remove tokens from ``_BANNED_TOKENS`` without a written
justification and a new DEC entry. The whole point of consolidating
the tuple here is that every brand-leak class lives in ONE place;
shrinking the set quietly weakens the defense.
"""
from __future__ import annotations


def _assemble(codepoints: tuple[int, ...]) -> str:
    """Build a string from explicit Unicode codepoints. Used so the
    banned-token literals never appear as substrings in source bytes."""
    return "".join(chr(cp) for cp in codepoints)


# DEC-031 original FIDIC scope.
_TOKEN_FIDIC_EN = _assemble((0x66, 0x69, 0x64, 0x69, 0x63))  # "f","i","d","i","c"
_TOKEN_FIDIC_BG = _assemble((0x444, 0x438, 0x434, 0x438, 0x43A))  # Cyrillic
# DEC-056 March-2026 POC project name set (consolidated from per-test
# _FORBIDDEN_STRINGS lists into the wall in commit 2026-04-11).
_TOKEN_POPOVICH_EN = _assemble(
    (0x70, 0x6F, 0x70, 0x6F, 0x76, 0x69, 0x63, 0x68)
)  # "p","o","p","o","v","i","c","h"
_TOKEN_POPOVICH_BG = _assemble(
    (0x43F, 0x43E, 0x43F, 0x43E, 0x432, 0x438, 0x447)
)  # Cyrillic equivalent
_TOKEN_KELD_EN = _assemble((0x6B, 0x65, 0x6C, 0x64))  # "k","e","l","d"
_TOKEN_KELD_BG = _assemble((0x43A, 0x435, 0x43B, 0x434))  # Cyrillic
_TOKEN_KOZLODUY_EN = _assemble(
    (0x6B, 0x6F, 0x7A, 0x6C, 0x6F, 0x64, 0x75, 0x79)
)  # "k","o","z","l","o","d","u","y"
_TOKEN_KOZLODUY_BG = _assemble(
    (0x43A, 0x43E, 0x437, 0x43B, 0x43E, 0x434, 0x443, 0x439)
)  # Cyrillic
_TOKEN_ENERGOBUILD_EN = _assemble(
    (0x65, 0x6E, 0x65, 0x72, 0x67, 0x6F, 0x62, 0x75, 0x69, 0x6C, 0x64)
)  # "e","n","e","r","g","o","b","u","i","l","d"
_TOKEN_SOLENOVA_EN = _assemble(
    (0x73, 0x6F, 0x6C, 0x65, 0x6E, 0x6F, 0x76, 0x61)
)  # "s","o","l","e","n","o","v","a"


# The canonical banned-token tuple. ORDER MATTERS for grep-friendly
# offender reporting (the wall reports the FIRST hit per line; tokens
# earlier in the tuple are reported first).
#
# Adding a new banned-token: add the codepoint-assembled constant
# above, append it to this tuple, file a new DEC entry citing the
# source incident, and update the wall test docstring + this module's
# docstring.
_BANNED_TOKENS: tuple[str, ...] = (
    _TOKEN_FIDIC_EN,
    _TOKEN_FIDIC_BG,
    _TOKEN_POPOVICH_EN,
    _TOKEN_POPOVICH_BG,
    _TOKEN_KELD_EN,
    _TOKEN_KELD_BG,
    _TOKEN_KOZLODUY_EN,
    _TOKEN_KOZLODUY_BG,
    _TOKEN_ENERGOBUILD_EN,
    _TOKEN_SOLENOVA_EN,
)


def has_banned_token(text: str) -> bool:
    """Return True if ``text`` (case-folded) contains any banned
    token substring.

    The matching is case-insensitive substring matching, identical
    to what the FIDIC regression wall does file-by-file. Used by the
    DEC-019 site (b) guard in
    ``contract_agent.tools.strands_adapters._has_zero_search_keyword``
    to reject model-fabricated banned-token queries before the search
    fires.
    """
    lower = text.lower()
    for token in _BANNED_TOKENS:
        if token in lower:
            return True
    return False


__all__ = ["_BANNED_TOKENS", "has_banned_token"]
