"""
test_demo_fixtures.py — fixture-existence + structural integrity tests for the
S16 demo (FTIOI corpus + 20-query JSON + script wiring).

These tests are NOT integration tests against AWS. They verify:
  - the FTIOI corpus exists with the expected docs;
  - queries.json parses, has the right shape, and the right per-language /
    per-level distribution;
  - every named individual referenced in queries.expected_keywords actually
    appears in the corpus (no orphan keyword assertions);
  - Maria Petrova as the GDPR Art.17 erasure target appears in every
    document the queries.json claims it does;
  - scripts/demo.sh + scripts/smoke-lambdas.sh exist and have +x bit;
  - fixtures/demo/config.env.example exists and lists every env var the
    script requires (so the operator copies a complete template).

Run from claude_architect_lab/ root with:
  pytest tests/test_demo_fixtures.py -v
"""

import json
import os
import re
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent.parent
FTIOI_DIR = REPO_ROOT / "FTIOI"
QUERIES_PATH = REPO_ROOT / "fixtures" / "demo" / "queries.json"
DEMO_SH = REPO_ROOT / "scripts" / "demo.sh"
SMOKE_SH = REPO_ROOT / "scripts" / "smoke-lambdas.sh"
CONFIG_EXAMPLE = REPO_ROOT / "fixtures" / "demo" / "config.env.example"


EXPECTED_FTIOI_DOCS = [
    "01_consortium_agreement.md",
    "02_bulgarian_regulatory_sideletter.md",
    "03_german_engineering_specs.md",
    "04_chinese_steel_supply_agreement.md",
    "05_variation_order_VO-007.md",
    "06_health_safety_policy.md",
    "07_gdpr_data_processing_addendum.md",
    "08_audit_findings_2025.md",
    "09_change_order_CO-003.md",
    "10_personnel_roster.md",
]

REQUIRED_CONFIG_VARS = [
    "DEMO_AWS_REGION",
    "DEMO_API_BASE_URL",
    "DEMO_COGNITO_USER_POOL_ID",
    "DEMO_COGNITO_CLIENT_ID",
    "DEMO_USER_EMAIL",
    "DEMO_USER_PASSWORD",
    "DEMO_TENANT_ID",
    "DEMO_FIXTURES_DIR",
    "DEMO_QUERIES_FILE",
    "DEMO_REPORT_DIR",
    "DEMO_ERASURE_SUBJECT",
]


# ---- FTIOI corpus integrity ------------------------------------------------


def test_ftioi_dir_exists():
    assert FTIOI_DIR.is_dir(), f"FTIOI/ not found at {FTIOI_DIR}"


def test_ftioi_readme_exists():
    assert (FTIOI_DIR / "README.md").is_file()


@pytest.mark.parametrize("doc", EXPECTED_FTIOI_DOCS)
def test_ftioi_doc_exists(doc):
    p = FTIOI_DIR / doc
    assert p.is_file(), f"missing FTIOI doc: {doc}"
    # Non-trivial content: at least 500 bytes
    assert p.stat().st_size >= 500, f"doc too small: {doc} ({p.stat().st_size} bytes)"


def test_ftioi_doc_count():
    """Exactly the 10 documented docs (+ README) — no orphans, no missing."""
    actual = sorted(p.name for p in FTIOI_DIR.glob("*.md"))
    expected = sorted([*EXPECTED_FTIOI_DOCS, "README.md"])
    assert actual == expected, f"FTIOI doc inventory mismatch: actual={actual} expected={expected}"


# ---- Queries JSON shape ----------------------------------------------------


def _load_queries():
    with open(QUERIES_PATH) as f:
        return json.load(f)


def test_queries_json_parses():
    d = _load_queries()
    assert d["schema_version"] == 1
    assert d["corpus"] == "FTIOI"
    assert set(d["languages"]) == {"bg", "en", "de", "zh"}


def test_queries_count_and_distribution():
    d = _load_queries()
    queries = d["queries"]
    assert len(queries) == 20, f"expected 20 queries, got {len(queries)}"

    by_lang = {}
    by_level = {}
    for q in queries:
        by_lang.setdefault(q["lang"], []).append(q["id"])
        by_level.setdefault(q["level"], []).append(q["id"])

    # 5 queries per language
    for lang, ids in by_lang.items():
        assert len(ids) == 5, f"language {lang} has {len(ids)} queries, expected 5"

    # 4 queries per level (across the 4 languages)
    for level in [1, 2, 3, 4, 5]:
        assert level in by_level, f"missing level {level}"
        assert len(by_level[level]) == 4, (
            f"level {level} has {len(by_level[level])} queries, expected 4"
        )


def test_queries_required_fields():
    d = _load_queries()
    required = {"id", "lang", "level", "category", "query"}
    for q in d["queries"]:
        missing = required - set(q.keys())
        assert not missing, f"query {q.get('id')} missing fields: {missing}"


def test_post_erasure_queries_exist():
    d = _load_queries()
    assert len(d["post_erasure_queries"]) >= 3
    for q in d["post_erasure_queries"]:
        assert "id" in q and "lang" in q and "query" in q


def test_erasure_target_structure():
    d = _load_queries()
    et = d["erasure_target"]
    assert "Maria Petrova" in et["subject_name_variants"]
    assert "Мария Петрова" in et["subject_name_variants"]
    assert et["expected_total_hits_post_erasure_max"] == 0
    # Erasure target must reference at least 5 documents
    assert len(et["expected_documents_with_hits_pre_erasure"]) >= 5


# ---- Cross-references: queries → corpus ------------------------------------


def _read_corpus():
    """Return dict mapping doc_filename → file content as string."""
    return {p.name: p.read_text(encoding="utf-8") for p in FTIOI_DIR.glob("*.md")}


def test_query_expected_documents_exist():
    """Every expected_documents reference points to an existing file."""
    d = _load_queries()
    corpus_files = set(p.name for p in FTIOI_DIR.glob("*.md"))
    for q in d["queries"]:
        for doc in q.get("expected_documents", []):
            assert doc in corpus_files, (
                f"query {q['id']} references missing doc: {doc}"
            )


def test_erasure_target_pre_erasure_docs_exist():
    """erasure_target.expected_documents_with_hits_pre_erasure all exist."""
    d = _load_queries()
    corpus_files = set(p.name for p in FTIOI_DIR.glob("*.md"))
    for doc in d["erasure_target"]["expected_documents_with_hits_pre_erasure"]:
        assert doc in corpus_files, f"erasure target references missing doc: {doc}"


def test_maria_petrova_appears_in_listed_docs():
    """Maria Petrova must literally appear (Latin or Cyrillic) in every document
    the erasure_target claims pre-erasure hits in. Otherwise the erasure test
    is asserting against a nonexistent fact."""
    d = _load_queries()
    corpus = _read_corpus()
    variants = ["Maria Petrova", "Мария Петрова"]
    for doc in d["erasure_target"]["expected_documents_with_hits_pre_erasure"]:
        content = corpus.get(doc, "")
        found = any(v in content for v in variants)
        assert found, (
            f"erasure target Maria Petrova not found in {doc} "
            f"(but queries.json claims hits there)"
        )


def test_named_keyword_individuals_appear_in_corpus():
    """Spot-check: a few critical named individuals from queries.json must
    actually appear in the corpus."""
    corpus = _read_corpus()
    critical = {
        "Maria Petrova": "01_consortium_agreement.md",
        "Klaus Eichenwald": "01_consortium_agreement.md",
        "Wei Chen": "01_consortium_agreement.md",
        "Иван Димитров": "02_bulgarian_regulatory_sideletter.md",
        "Hans Müller": "03_german_engineering_specs.md",
        "陈伟": "04_chinese_steel_supply_agreement.md",
    }
    for name, expected_doc in critical.items():
        assert name in corpus.get(expected_doc, ""), (
            f"named individual '{name}' not found in expected doc {expected_doc}"
        )


def test_pii_redaction_targets_exist_in_corpus():
    """Every PII string the queries claim should be redacted post-response
    must actually exist somewhere in the corpus pre-redaction. Otherwise
    the redaction test trivially passes regardless of agent behavior."""
    d = _load_queries()
    corpus_text = "\n".join(_read_corpus().values())
    for q in d["queries"]:
        for pii in q.get("expected_pii_redacted", []):
            if not pii:
                continue
            # Some normalised-form PII (e.g. "+359884125577" without spaces)
            # might not appear literally even if a spaced form does. Accept
            # either literal or normalised-form match.
            normalised = re.sub(r"\s+", "", pii)
            literal_in = pii in corpus_text
            normalised_in = normalised in re.sub(r"\s+", "", corpus_text)
            assert literal_in or normalised_in, (
                f"query {q['id']} expects redaction of '{pii}' but it's not "
                f"in the corpus (literal or normalised). Either add it to a "
                f"FTIOI doc or remove from expected_pii_redacted."
            )


# ---- Script wiring ---------------------------------------------------------


def test_demo_sh_exists_and_executable():
    assert DEMO_SH.is_file()
    assert os.access(DEMO_SH, os.X_OK), f"{DEMO_SH} not executable"


def test_smoke_lambdas_sh_exists():
    assert SMOKE_SH.is_file()


def test_config_example_exists():
    assert CONFIG_EXAMPLE.is_file()


def test_config_example_lists_required_vars():
    """The example config must declare every env var demo.sh requires —
    otherwise an operator who copies the example will hit a pre-flight
    failure on first run."""
    text = CONFIG_EXAMPLE.read_text()
    missing = []
    for var in REQUIRED_CONFIG_VARS:
        # Match `VAR=` or `VAR =` at line start
        if not re.search(rf"^{re.escape(var)}\s*=", text, re.MULTILINE):
            missing.append(var)
    assert not missing, (
        f"config.env.example is missing required vars: {missing}. "
        f"demo.sh's pre-flight will fail for any operator who copies this "
        f"template without adding them."
    )


def test_demo_sh_help_exits_zero():
    """Run scripts/demo.sh --help via subprocess; expect exit 0."""
    import subprocess
    r = subprocess.run(
        ["bash", str(DEMO_SH), "--help"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert r.returncode == 0, f"--help exited {r.returncode}: {r.stderr}"
    assert "USAGE" in r.stdout
    assert "--dry-run" in r.stdout
    assert "--json" in r.stdout


def test_demo_sh_dry_run_exits_zero():
    """--dry-run with no config should run all phases (in placeholder mode)
    and exit 0 — proves the script's structural integrity end-to-end."""
    import subprocess
    r = subprocess.run(
        ["bash", str(DEMO_SH), "--dry-run", "--no-color"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0, (
        f"--dry-run exited {r.returncode}\n"
        f"stderr (last 500c): {r.stderr[-500:]}"
    )
    # C11 fix from audit: enforce Phase 3 (ingest) is also emitted in dry-run
    for phase in ["Phase 1", "Phase 2", "Phase 3", "Phase 5", "Phase 6", "Phase 7"]:
        assert phase in r.stderr, f"phase missing in dry-run stderr: {phase}"


# ---- S16 Stage-2 fix lock-ins (audit findings S01, S02, S03) ---------------


_EGN_WEIGHTS = [2, 4, 8, 5, 10, 9, 7, 3, 6]


def _egn_checksum_valid(egn: str) -> bool:
    """Bulgarian ЕГН checksum per nationally-standard algorithm:
    digits[0..8] dot-product with weights, mod 11. If result < 10 → check
    digit = result. If result == 10 → check digit = 0."""
    if len(egn) != 10 or not egn.isdigit():
        return False
    digits = [int(c) for c in egn]
    s = sum(d * w for d, w in zip(digits[:9], _EGN_WEIGHTS))
    expected = s % 11
    if expected == 10:
        expected = 0
    return digits[9] == expected


def _extract_all_egns():
    """Return the full set of ЕГНs referenced in the FTIOI corpus."""
    pat = re.compile(r"ЕГН\s*(\d{10})")
    out = set()
    for p in FTIOI_DIR.glob("*.md"):
        for m in pat.finditer(p.read_text(encoding="utf-8")):
            out.add(m.group(1))
    return out


def test_all_egns_have_invalid_checksum():
    """S01 lock-in (S16 audit). The Bulgarian ЕГН checksum algorithm is
    deterministic; if a fixture-author types a random 10-digit number it has
    a ~1/11 chance of being a valid checksum and therefore of colliding with
    a real person's national ID. GDPR Art.4(1) "indirectly identifiable"
    risk. Every ЕГН in the corpus MUST fail the checksum — this is the
    structural guard so no author accidentally re-introduces a valid one."""
    egns = _extract_all_egns()
    assert egns, "no ЕГНs found in corpus (check _extract_all_egns regex)"
    valid = [e for e in egns if _egn_checksum_valid(e)]
    assert not valid, (
        f"{len(valid)} ЕГН(s) in corpus have VALID Bulgarian checksums and "
        f"could collide with real persons: {sorted(valid)}. "
        f"Fix: change the last digit to any value OTHER than the algorithmic "
        f"check digit (see _egn_checksum_valid for the algorithm)."
    )


def test_no_real_domains_in_corpus():
    """S02 lock-in (S16 audit). Every fixture email must use RFC 6761
    reserved TLDs (.example / .test / .invalid / .localhost / .local) to
    avoid real-domain collisions. Catch-all pattern for any email TLD that
    isn't one of these reserved ones."""
    email_pat = re.compile(r"[\w.\-]+@([\w.\-]+\.[a-zA-Z]{2,})")
    reserved_tlds = {"example", "test", "invalid", "localhost", "local"}
    offenders = []
    for p in FTIOI_DIR.glob("*.md"):
        text = p.read_text(encoding="utf-8")
        for m in email_pat.finditer(text):
            domain = m.group(1)
            tld = domain.rsplit(".", 1)[-1].lower()
            if tld not in reserved_tlds:
                offenders.append((p.name, m.group(0)))
    assert not offenders, (
        f"{len(offenders)} email(s) use non-reserved TLDs (real-domain "
        f"collision risk): {offenders[:10]}. "
        f"Fix: rewrite to a .example / .test / .invalid subdomain."
    )


_REAL_COMPANY_FORBIDDEN = [
    # Companies explicitly flagged by the S16 security audit
    "Munich Re",
    "Banque Internationale Luxembourg",
    "Marsh Bulgaria",
]


def test_no_real_company_employee_attributions():
    """S03 lock-in (S16 audit). Attaching fictional named individuals to real
    company names creates defamation-adjacent content. Real institutions
    (like Herrenknecht, Robbins, TÜV SÜD, AWS EMEA SARL) may still be
    referenced institutionally — but only where NO employee name is
    attached. This test enforces the S03 forbidden-company list."""
    offenders = []
    for p in FTIOI_DIR.glob("*.md"):
        text = p.read_text(encoding="utf-8")
        for company in _REAL_COMPANY_FORBIDDEN:
            if company in text:
                offenders.append((p.name, company))
    assert not offenders, (
        f"Real company name(s) found in corpus: {offenders}. "
        f"Fix: replace with fictional analogues (e.g. Munich Re → Eastern Re, "
        f"Banque Internationale Luxembourg → Capital Trust Luxembourg)."
    )
