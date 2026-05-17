"""Validate SonarCloud External Issues JSON shape (T142 Pass-2 T-Q-10).

The AI lens emits findings in SonarCloud's External Issues JSON format
so that — when the SonarCloud free tier eventually accepts external
issues — the migration is a one-line workflow change (toggle
``sonar.externalIssuesReportPaths``). These tests fence the JSON shape
against the documented spec so a regex / template drift in
``_emit_sonar_json`` doesn't silently break the future migration.

Spec reference:
  https://docs.sonarcloud.io/advanced-setup/languages/generic-issue-data/

Schema requirements (per docs, summarized):
  - Top-level object with key ``issues`` (required, array).
  - Each issue object MUST have:
      engineId: str
      ruleId: str
      severity: BLOCKER | CRITICAL | MAJOR | MINOR | INFO
      type: BUG | VULNERABILITY | CODE_SMELL
      primaryLocation: { message: str, filePath: str,
                         textRange: { startLine: int [, endLine: int] } }
  - Optional fields not exercised here: secondaryLocations, effortMinutes.

We do NOT depend on the ``jsonschema`` package — Sonar's published
spec is small enough to express directly as Python assertions, and
avoiding the dep keeps the CI install footprint minimal (Snyk SCA
gates fewer transitive deps).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_AI_LENS_PATH = _REPO_ROOT / "scripts" / "ci" / "ai-lens.py"

_VALID_SEVERITIES = {"BLOCKER", "CRITICAL", "MAJOR", "MINOR", "INFO"}
_VALID_TYPES = {"BUG", "VULNERABILITY", "CODE_SMELL"}


def _load_ai_lens():
    spec = importlib.util.spec_from_file_location("ai_lens_mod", _AI_LENS_PATH)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ai_lens_mod"] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def ai_lens():
    return _load_ai_lens()


def _make_finding(ai_lens, severity: str = "P1", lens: str = "correctness"):
    return ai_lens.Finding(
        severity=severity,
        lens=lens,
        gap="dec-019-violation",
        file="contract_agent/agent.py",
        line=42,
        finding="some finding text",
        rationale="some rationale",
        fix_recommendation="some fix",
    )


def _validate_sonar_issue(issue: dict) -> None:
    """Assert a single issue object matches SonarCloud's required schema."""
    # Required top-level keys
    for key in ("engineId", "ruleId", "severity", "type", "primaryLocation"):
        assert key in issue, f"missing required key: {key}"

    assert isinstance(issue["engineId"], str) and issue["engineId"]
    assert isinstance(issue["ruleId"], str) and issue["ruleId"]
    assert issue["severity"] in _VALID_SEVERITIES, f"severity: {issue['severity']}"
    assert issue["type"] in _VALID_TYPES, f"type: {issue['type']}"

    loc = issue["primaryLocation"]
    assert isinstance(loc, dict)
    for key in ("message", "filePath", "textRange"):
        assert key in loc, f"primaryLocation missing key: {key}"
    assert isinstance(loc["message"], str) and loc["message"]
    assert isinstance(loc["filePath"], str) and loc["filePath"]

    tr = loc["textRange"]
    assert isinstance(tr, dict)
    assert "startLine" in tr
    assert isinstance(tr["startLine"], int)
    assert tr["startLine"] >= 1, "startLine must be 1-based positive integer"
    if "endLine" in tr:
        assert isinstance(tr["endLine"], int)
        assert tr["endLine"] >= tr["startLine"]


def test_emits_valid_sonar_envelope_with_no_findings(ai_lens, tmp_path: Path):
    """Empty findings array still emits a valid issues envelope."""
    out = tmp_path / "ai-lens-empty.json"
    ai_lens._emit_sonar_json([], out)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert "issues" in data
    assert data["issues"] == []


def test_emits_valid_sonar_envelope_with_findings(ai_lens, tmp_path: Path):
    """A handful of varied findings produce a schema-valid envelope."""
    findings = [
        _make_finding(ai_lens, severity="P0", lens="security"),
        _make_finding(ai_lens, severity="P1", lens="correctness"),
        _make_finding(ai_lens, severity="P2", lens="test-quality"),
        _make_finding(ai_lens, severity="P3", lens="honesty"),
    ]
    out = tmp_path / "ai-lens.json"
    ai_lens._emit_sonar_json(findings, out)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert "issues" in data
    issues = data["issues"]
    assert isinstance(issues, list)
    assert len(issues) == len(findings)
    for issue in issues:
        _validate_sonar_issue(issue)


def test_severity_mapping_correctness(ai_lens, tmp_path: Path):
    """P0→BLOCKER, P1→CRITICAL, P2→MAJOR, P3→MINOR."""
    expectations = {
        "P0": "BLOCKER",
        "P1": "CRITICAL",
        "P2": "MAJOR",
        "P3": "MINOR",
    }
    out = tmp_path / "sev.json"
    findings = [_make_finding(ai_lens, severity=p) for p in expectations]
    ai_lens._emit_sonar_json(findings, out)
    data = json.loads(out.read_text(encoding="utf-8"))
    for finding, issue in zip(findings, data["issues"], strict=False):
        assert issue["severity"] == expectations[finding.severity]


def test_type_mapping_correctness(ai_lens, tmp_path: Path):
    """security→VULNERABILITY, correctness→BUG, test-quality→CODE_SMELL, honesty→BUG."""
    expectations = {
        "security": "VULNERABILITY",
        "correctness": "BUG",
        "honesty": "BUG",
        "test-quality": "CODE_SMELL",
    }
    out = tmp_path / "type.json"
    findings = [_make_finding(ai_lens, lens=lens_name) for lens_name in expectations]
    ai_lens._emit_sonar_json(findings, out)
    data = json.loads(out.read_text(encoding="utf-8"))
    for finding, issue in zip(findings, data["issues"], strict=False):
        assert issue["type"] == expectations[finding.lens]


def test_unknown_severity_defaults_to_info(ai_lens, tmp_path: Path):
    """A finding with an unexpected severity drops to INFO (safe default)."""
    weird = _make_finding(ai_lens, severity="P9-NONSENSE")
    out = tmp_path / "weird.json"
    ai_lens._emit_sonar_json([weird], out)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["issues"][0]["severity"] == "INFO"


def test_unknown_lens_defaults_to_bug(ai_lens, tmp_path: Path):
    """A finding with an unexpected lens drops to BUG (safe default)."""
    weird = _make_finding(ai_lens, lens="hallucination-nonsense")
    out = tmp_path / "weird-lens.json"
    ai_lens._emit_sonar_json([weird], out)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["issues"][0]["type"] == "BUG"


def test_line_normalization_to_minimum_1(ai_lens, tmp_path: Path):
    """A finding with line=0 normalizes to startLine=1 (Sonar requires >= 1)."""
    f = ai_lens.Finding(
        severity="P2",
        lens="correctness",
        gap="some-gap",
        file="contract_agent/agent.py",
        line=0,  # could happen on a file-level finding
        finding="text",
        rationale="rationale",
        fix_recommendation="fix",
    )
    out = tmp_path / "line.json"
    ai_lens._emit_sonar_json([f], out)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["issues"][0]["primaryLocation"]["textRange"]["startLine"] == 1
    assert data["issues"][0]["primaryLocation"]["textRange"]["endLine"] == 1


def test_dry_run_emits_schema_valid_json(ai_lens, tmp_path: Path):
    """The --dry-run smoke-test produces a schema-valid envelope.

    Ensures `_dry_run_findings` doesn't drift its synthetic fields
    out of the Sonar shape.
    """
    findings = ai_lens._dry_run_findings()
    out = tmp_path / "dry-run.json"
    ai_lens._emit_sonar_json(findings, out)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert "issues" in data
    for issue in data["issues"]:
        _validate_sonar_issue(issue)
