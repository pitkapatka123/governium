"""Unit tests for ``scripts/ci/sha_pin_audit.py`` (T142 Pass-2 T-Q-02).

The audit is a CI gate that fails the PR when ANY ``uses:`` line in
``.github/workflows/*.{yml,yaml}`` is pinned to a floating tag, a
short SHA, or no ref at all. These tests fence the gate's behavior
on positive (clean) + negative (offending) fixtures, written into
a ``tmp_path`` so the real workflow files are NEVER mutated.

Rationale: the audit is the first line of supply-chain defense in
the CI pipeline. Without unit tests, an accidental regex regression
(e.g., the `\\s+` becoming `\\s*` and silently accepting `uses:@<ref>`)
would land as a silent CI-wide outage of the SHA-pin discipline.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

# Module-loader plumbing. ``scripts/ci/sha_pin_audit.py`` lives outside
# the ``contract_agent`` package; loading via importlib keeps the test
# self-contained (no PYTHONPATH manipulation, no package-init side
# effects).
_REPO_ROOT = Path(__file__).resolve().parent.parent
_AUDIT_PATH = _REPO_ROOT / "scripts" / "ci" / "sha_pin_audit.py"


def _load_audit_module():
    spec = importlib.util.spec_from_file_location("_sha_pin_audit", _AUDIT_PATH)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def audit():
    return _load_audit_module()


# -----------------------------------------------------------------
# Positive — clean workflows (all SHA-pinned)
# -----------------------------------------------------------------


def test_clean_workflow_passes(tmp_path: Path, audit):
    """A workflow with every uses: SHA-pinned exits 0."""
    wf = tmp_path / "clean.yml"
    wf.write_text(
        "jobs:\n"
        "  build:\n"
        "    runs-on: ubuntu-24.04\n"
        "    steps:\n"
        "      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683\n"
        "      - uses: actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065\n",
        encoding="utf-8",
    )
    rc = audit.main([str(tmp_path)])
    assert rc == 0


def test_clean_workflow_with_list_dash_marker(tmp_path: Path, audit):
    """uses: lines under a list-dash marker still parse correctly."""
    wf = tmp_path / "clean-dash.yml"
    wf.write_text(
        "jobs:\n"
        "  build:\n"
        "    steps:\n"
        "      - name: checkout\n"
        "        uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683\n",
        encoding="utf-8",
    )
    assert audit.main([str(tmp_path)]) == 0


def test_local_action_path_exempted(tmp_path: Path, audit):
    """Local action paths (./foo or ../foo) and docker:// URIs are exempt."""
    wf = tmp_path / "local.yml"
    wf.write_text(
        "jobs:\n"
        "  build:\n"
        "    steps:\n"
        "      - uses: ./my-local-action\n"
        "      - uses: ../shared/action\n"
        "      - uses: docker://node:18\n",
        encoding="utf-8",
    )
    assert audit.main([str(tmp_path)]) == 0


def test_commented_uses_line_ignored(tmp_path: Path, audit):
    """A ``uses:`` line preceded by ``#`` is parsed as a YAML comment.

    The audit regex anchors at start-of-line then allows optional
    whitespace + optional ``- ``. A ``#`` prefix is NOT consumed by
    the optional list-marker pattern, so commented lines do not match
    the ``uses:`` literal and are correctly skipped.
    """
    wf = tmp_path / "commented.yml"
    wf.write_text(
        "jobs:\n"
        "  build:\n"
        "    steps:\n"
        "      # - uses: actions/checkout@v6\n"
        "      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683\n",
        encoding="utf-8",
    )
    assert audit.main([str(tmp_path)]) == 0


# -----------------------------------------------------------------
# Negative — floating tags / short SHA / missing ref
# -----------------------------------------------------------------


def test_floating_tag_v_prefix_rejected(tmp_path: Path, audit):
    """`@v6` style floating tag fails (most common drift pattern)."""
    wf = tmp_path / "drift.yml"
    wf.write_text(
        "jobs:\n" "  build:\n" "    steps:\n" "      - uses: actions/checkout@v6\n",
        encoding="utf-8",
    )
    assert audit.main([str(tmp_path)]) == 2


def test_floating_tag_main_rejected(tmp_path: Path, audit):
    """`@main` branch ref is a floating tag (supply-chain attack vector)."""
    wf = tmp_path / "drift-main.yml"
    wf.write_text(
        "jobs:\n" "  build:\n" "    steps:\n" "      - uses: snyk/actions/python-3.12@main\n",
        encoding="utf-8",
    )
    assert audit.main([str(tmp_path)]) == 2


def test_short_sha_rejected(tmp_path: Path, audit):
    """A 7-char SHA prefix is a short SHA — must pin to the full 40."""
    wf = tmp_path / "short.yml"
    wf.write_text(
        "jobs:\n" "  build:\n" "    steps:\n" "      - uses: actions/checkout@11bd719\n",
        encoding="utf-8",
    )
    assert audit.main([str(tmp_path)]) == 2


def test_missing_ref_rejected(tmp_path: Path, audit):
    """A bare `uses: actions/checkout` (no @<ref>) fails."""
    wf = tmp_path / "missing.yml"
    wf.write_text(
        "jobs:\n" "  build:\n" "    steps:\n" "      - uses: actions/checkout\n",
        encoding="utf-8",
    )
    assert audit.main([str(tmp_path)]) == 2


def test_mixed_clean_and_drift_rejected(tmp_path: Path, audit):
    """A single floating ref in a clean file still fails the gate."""
    wf = tmp_path / "mixed.yml"
    wf.write_text(
        "jobs:\n"
        "  build:\n"
        "    steps:\n"
        "      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683\n"
        "      - uses: actions/setup-python@v6\n",
        encoding="utf-8",
    )
    assert audit.main([str(tmp_path)]) == 2


# -----------------------------------------------------------------
# Edge cases
# -----------------------------------------------------------------


def test_nonexistent_path_returns_1(tmp_path: Path, audit):
    """Bad input path returns 1 (script error), not 2 (audit failure)."""
    bogus = tmp_path / "no-such-dir"
    assert audit.main([str(bogus)]) == 1


def test_empty_directory_passes(tmp_path: Path, audit):
    """A directory with no .yml/.yaml files reports OK (vacuous truth)."""
    (tmp_path / "no-workflows").mkdir()
    assert audit.main([str(tmp_path / "no-workflows")]) == 0


def test_yaml_extension_also_scanned(tmp_path: Path, audit):
    """Both .yml and .yaml are scanned."""
    yml = tmp_path / "a.yml"
    yml.write_text(
        "jobs:\n"
        "  a:\n"
        "    steps:\n"
        "      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683\n",
        encoding="utf-8",
    )
    yaml = tmp_path / "b.yaml"
    # b.yaml has a floating ref — gate must catch it across extensions
    yaml.write_text(
        "jobs:\n" "  b:\n" "    steps:\n" "      - uses: actions/checkout@v6\n",
        encoding="utf-8",
    )
    assert audit.main([str(tmp_path)]) == 2


def test_uppercase_hex_sha_rejected(tmp_path: Path, audit):
    """SHA digests are lowercase hex; uppercase hex is a malformed ref."""
    wf = tmp_path / "upper.yml"
    wf.write_text(
        "jobs:\n"
        "  build:\n"
        "    steps:\n"
        "      - uses: actions/checkout@11BD71901BBE5B1630CEEA73D27597364C9AF683\n",
        encoding="utf-8",
    )
    # The 40-char hex matcher is case-sensitive; this should reject.
    assert audit.main([str(tmp_path)]) == 2
