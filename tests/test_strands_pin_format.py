"""
Sprint 2 W1 — design-004 sub-decision F + Test plan §1.

Locks the exact-equality pin format for strands-agents in
claude_architect_lab/requirements.txt. Same regex used by
scripts/check-strands-pin.sh — pytest gate AND CI gate fire
the identical check.

Why duplicate the bash and pytest gates: the CI gate fails the
PR build deterministically; the pytest gate fires during
local-dev test runs and catches regressions BEFORE the operator
pushes. Two-channel detection is cheap.
"""
import re
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS_PATH = REPO_ROOT / "requirements.txt"

# Same regex as scripts/check-strands-pin.sh. Kept in sync by hand;
# any future amendment must update both. See design-004 sub-decision F.
_STRANDS_PIN_REGEX = re.compile(r"^strands-agents==[0-9]+\.[0-9]+\.[0-9]+$")
_ANTHROPIC_PIN_REGEX = re.compile(r"^anthropic==[0-9]+\.[0-9]+\.[0-9]+$")


def _read_requirements() -> list[str]:
    """Return non-blank, non-comment lines from requirements.txt."""
    with REQUIREMENTS_PATH.open("r", encoding="utf-8") as f:
        return [
            line.strip()
            for line in f.readlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]


class TestStrandsPinFormat:
    """design-004 sub-decision F — exact-equality pin format."""

    def test_strands_agents_pin_exists_and_exact_equality(self):
        """strands-agents MUST be pinned exactly once at ==X.Y.Z."""
        lines = _read_requirements()
        matches = [ln for ln in lines if _STRANDS_PIN_REGEX.match(ln)]
        assert len(matches) == 1, (
            f"Expected exactly one line matching '^strands-agents==X.Y.Z$' "
            f"in requirements.txt; got {len(matches)} matches: {matches!r}"
        )

    def test_strands_agents_no_floating_constraint(self):
        """No `~=`, no `>=`, no comma-extras."""
        lines = _read_requirements()
        bad_patterns = [
            ln for ln in lines
            if ln.startswith("strands-agents") and not _STRANDS_PIN_REGEX.match(ln)
        ]
        assert not bad_patterns, (
            f"strands-agents pin format violation. DEC-029 + design-004 "
            f"require exact-equality. Found: {bad_patterns!r}"
        )

    def test_anthropic_direct_pin_present(self):
        """design-001 sub-decision C / design-004 §1 — keep anthropic
        as a DIRECT pin even though Strands' AnthropicModel depends on it
        transitively. Direct pin gives Snyk a faster CVE alert on our
        own dependency surface, and forces explicit version control over
        the dormant killswitch path's SDK."""
        lines = _read_requirements()
        matches = [ln for ln in lines if _ANTHROPIC_PIN_REGEX.match(ln)]
        assert len(matches) == 1, (
            f"Expected exactly one line matching '^anthropic==X.Y.Z$' "
            f"in requirements.txt; got {len(matches)} matches: {matches!r}"
        )
