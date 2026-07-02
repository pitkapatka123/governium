#!/usr/bin/env bash
# GOV-71: Apply CI SHA-pinning + license-checker pin + Snyk auth coverage
#
# Run this script from the repo root on a branch with the workflow files
# you want to update. Requires:
#   - gh CLI, authenticated (gh auth login)
#   - python3
#   - git (committed/clean working tree recommended before running)
#
# Usage:
#   cd <repo-root>
#   bash scripts/pin-ci-actions.sh
#
# The script is idempotent: running it twice on already-pinned files is safe.

set -euo pipefail
REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "${REPO_ROOT}"

# -------------------------------------------------------
# 1. Resolve tag → commit SHA via GitHub API
#    Handles both lightweight and annotated tags.
# -------------------------------------------------------
resolve_sha() {
  local owner_repo="$1"  # e.g. "actions/checkout"
  local tag="$2"          # e.g. "v6"
  local obj
  obj="$(gh api "repos/${owner_repo}/git/ref/tags/${tag}")"
  local sha type
  sha="$(echo "${obj}" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['object']['sha'])")"
  type="$(echo "${obj}" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d['object']['type'])")"
  # Annotated tags: object is a tag object, not a commit — dereference once.
  if [ "${type}" = "tag" ]; then
    sha="$(gh api "repos/${owner_repo}/git/tags/${sha}" \
           --jq '.object.sha')"
  fi
  echo "${sha}"
}

echo "=== Resolving action SHAs via GitHub API ==="
SHA_CHECKOUT="$(   resolve_sha "actions/checkout"                              "v6"     )"
SHA_GITLEAKS="$(   resolve_sha "gitleaks/gitleaks-action"                      "v2"     )"
SHA_AWS_CREDS="$(  resolve_sha "aws-actions/configure-aws-credentials"         "v5"     )"
SHA_AWS_SM="$(     resolve_sha "aws-actions/aws-secretsmanager-get-secrets"    "v2"     )"
SHA_SONAR_SCAN="$( resolve_sha "SonarSource/sonarqube-scan-action"             "v7"     )"
SHA_SONAR_GATE="$( resolve_sha "SonarSource/sonarqube-quality-gate-action"     "v1.2.0" )"
SHA_SETUP_NODE="$( resolve_sha "actions/setup-node"                            "v4"     )"
SHA_SETUP_PY="$(   resolve_sha "actions/setup-python"                          "v5"     )"
SHA_UPLOAD="$(     resolve_sha "actions/upload-artifact"                       "v4"     )"
SHA_DOWNLOAD="$(   resolve_sha "actions/download-artifact"                     "v4"     )"

echo ""
echo "=== Tag → SHA Resolution Table ==="
printf "%-60s %s\n" "Action@Tag" "SHA"
printf "%-60s %s\n" "----------" "---"
printf "%-60s %s\n" "actions/checkout@v6"                              "${SHA_CHECKOUT}"
printf "%-60s %s\n" "gitleaks/gitleaks-action@v2"                     "${SHA_GITLEAKS}"
printf "%-60s %s\n" "aws-actions/configure-aws-credentials@v5"        "${SHA_AWS_CREDS}"
printf "%-60s %s\n" "aws-actions/aws-secretsmanager-get-secrets@v2"   "${SHA_AWS_SM}"
printf "%-60s %s\n" "SonarSource/sonarqube-scan-action@v7"            "${SHA_SONAR_SCAN}"
printf "%-60s %s\n" "SonarSource/sonarqube-quality-gate-action@v1.2.0" "${SHA_SONAR_GATE}"
printf "%-60s %s\n" "actions/setup-node@v4"                           "${SHA_SETUP_NODE}"
printf "%-60s %s\n" "actions/setup-python@v5"                         "${SHA_SETUP_PY}"
printf "%-60s %s\n" "actions/upload-artifact@v4"                      "${SHA_UPLOAD}"
printf "%-60s %s\n" "actions/download-artifact@v4"                    "${SHA_DOWNLOAD}"
echo ""

# -------------------------------------------------------
# 2. Apply changes via Python (reliable string replacement
#    without sed globbing/escaping issues on long SHA strings)
# -------------------------------------------------------
python3 - \
  "${SHA_CHECKOUT}" "${SHA_GITLEAKS}" "${SHA_AWS_CREDS}" "${SHA_AWS_SM}" \
  "${SHA_SONAR_SCAN}" "${SHA_SONAR_GATE}" "${SHA_SETUP_NODE}" "${SHA_SETUP_PY}" \
  "${SHA_UPLOAD}" "${SHA_DOWNLOAD}" \
  << 'PYEOF'
import sys, textwrap

(SHA_CHECKOUT, SHA_GITLEAKS, SHA_AWS_CREDS, SHA_AWS_SM,
 SHA_SONAR_SCAN, SHA_SONAR_GATE, SHA_SETUP_NODE, SHA_SETUP_PY,
 SHA_UPLOAD, SHA_DOWNLOAD) = sys.argv[1:]

# --- 2a. SHA-pin substitution table (old → new) ---
PINS = [
    ("actions/checkout@v6",
     f"actions/checkout@{SHA_CHECKOUT} # v6"),
    ("gitleaks/gitleaks-action@v2",
     f"gitleaks/gitleaks-action@{SHA_GITLEAKS} # v2"),
    ("aws-actions/configure-aws-credentials@v5",
     f"aws-actions/configure-aws-credentials@{SHA_AWS_CREDS} # v5"),
    ("aws-actions/aws-secretsmanager-get-secrets@v2",
     f"aws-actions/aws-secretsmanager-get-secrets@{SHA_AWS_SM} # v2"),
    ("SonarSource/sonarqube-scan-action@v7",
     f"SonarSource/sonarqube-scan-action@{SHA_SONAR_SCAN} # v7"),
    ("SonarSource/sonarqube-quality-gate-action@v1.2.0",
     f"SonarSource/sonarqube-quality-gate-action@{SHA_SONAR_GATE} # v1.2.0"),
    ("actions/setup-node@v4",
     f"actions/setup-node@{SHA_SETUP_NODE} # v4"),
    ("actions/setup-python@v5",
     f"actions/setup-python@{SHA_SETUP_PY} # v5"),
    ("actions/upload-artifact@v4",
     f"actions/upload-artifact@{SHA_UPLOAD} # v4"),
    ("actions/download-artifact@v4",
     f"actions/download-artifact@{SHA_DOWNLOAD} # v4"),
]

def apply_pins(filepath):
    with open(filepath) as fh:
        content = fh.read()
    for old, new in PINS:
        content = content.replace(old, new)
    with open(filepath, "w") as fh:
        fh.write(content)
    print(f"  Pinned: {filepath}")

print("=== Applying SHA pins to workflow files ===")
apply_pins(".github/workflows/pr.yml")
apply_pins(".github/workflows/release.yml")
apply_pins(".github/workflows/spacy-models.yml")

# --- 2b. Pin npx license-checker to exact version ---
# license-checker@25.0.1 is the last stable release.
# Verify with: npm view license-checker version
print("\n=== Pinning npx license-checker ===")
with open(".github/workflows/pr.yml") as fh:
    pr = fh.read()

OLD_LC = "npx license-checker \\"
NEW_LC = "npx license-checker@25.0.1 \\"
if OLD_LC in pr:
    pr = pr.replace(OLD_LC, NEW_LC)
    with open(".github/workflows/pr.yml", "w") as fh:
        fh.write(pr)
    print("  license-checker pinned to @25.0.1")
elif "npx license-checker@" in pr:
    print("  license-checker already version-pinned — skipped")
else:
    print("  WARNING: could not find 'npx license-checker' in pr.yml — check manually")

# --- 2c. Add Snyk SCA step for requirements-auth.txt ---
print("\n=== Adding Snyk SCA for requirements-auth.txt ===")
with open(".github/workflows/pr.yml") as fh:
    pr = fh.read()

SNYK_AUTH_STEP = textwrap.dedent("""\

      # --- Snyk SCA: Lambda authorizer dependencies (GOV-71) ---
      # snyk/actions v1.0.0 — same SHA pin as main Python SCA step above
      - name: Snyk SCA — Python authorizer (fail on High)
        uses: snyk/actions/python-3.12@9adf32b1121593767fc3c057af55b55db032dc04
        env:
          SNYK_TOKEN: ${{ env.SNYK_TOKEN }}
        with:
          args: --file=requirements-auth.txt --severity-threshold=high
""")

# Insert after the requirements.txt Snyk step
ANCHOR = "          args: --file=requirements.txt --severity-threshold=high\n"
if "requirements-auth.txt" not in pr:
    if ANCHOR in pr:
        idx = pr.index(ANCHOR) + len(ANCHOR)
        pr = pr[:idx] + SNYK_AUTH_STEP + pr[idx:]
        with open(".github/workflows/pr.yml", "w") as fh:
            fh.write(pr)
        print("  Added Snyk SCA step for requirements-auth.txt")
    else:
        print("  WARNING: anchor line not found in pr.yml — add Snyk auth step manually")
else:
    print("  requirements-auth.txt Snyk step already present — skipped")

# --- 2d. Add tag-pin enforcement lint job ---
print("\n=== Adding tag-pin enforcement lint job ===")
with open(".github/workflows/pr.yml") as fh:
    pr = fh.read()

LINT_JOB = f"""
  # -------------------------------------------------------
  # Job: lint-action-pins — enforce SHA-pinned actions (GOV-71)
  # Greps all workflows for tag-pinned uses: (@vN form) and
  # fails if any are found. Zero exemptions.
  # -------------------------------------------------------
  lint-action-pins:
    name: "\\U0001f512 Lint \\u2014 SHA-pinned actions only"
    runs-on: ubuntu-24.04
    steps:
      - uses: actions/checkout@{SHA_CHECKOUT} # v6
        with:
          fetch-depth: 0
      - name: Fail on tag-pinned actions
        run: |
          if grep -rEn 'uses: .*@v[0-9]' .github/workflows/; then
            echo "::error::Tag-pinned actions found above. All actions must use @<40-hex-sha> # <tag> form (GOV-71)."
            exit 1
          fi
          echo "All actions are SHA-pinned. ✓"
"""

if "lint-action-pins:" not in pr:
    pr = pr.rstrip("\n") + "\n" + LINT_JOB + "\n"
    with open(".github/workflows/pr.yml", "w") as fh:
        fh.write(pr)
    print("  Added lint-action-pins job")
else:
    print("  lint-action-pins job already present — skipped")

print("\n=== All changes applied. ===")
print("Next steps:")
print("  git diff .github/workflows/")
print("  git add .github/workflows/")
print("  git commit -m 'GOV-71: SHA-pin all CI actions, pin license-checker, extend Snyk'")
print("  git push")
PYEOF

# -------------------------------------------------------
# 3. Verify acceptance criteria
# -------------------------------------------------------
echo ""
echo "=== Verifying acceptance criteria ==="
echo ""
echo "--- Remaining tag-pinned actions (should be empty): ---"
if grep -rEn 'uses: .*@v[0-9]' .github/workflows/ 2>/dev/null; then
  echo ""
  echo "ERROR: tag-pinned actions still found. Check output above."
  exit 1
else
  echo "  (none — all actions are SHA-pinned) ✓"
fi

echo ""
echo "--- PyJWT/cryptography pin-parity check (requirements.txt vs requirements-auth.txt): ---"
python3 - << 'PARITYEOF'
import re, sys

def extract_pins(filepath):
    pins = {}
    for line in open(filepath):
        line = line.strip()
        if line.startswith('#') or not line:
            continue
        # Match: PackageName[extras]==version or PackageName==version
        m = re.match(r'^([\w\-]+(?:\[[^\]]+\])?)==([\S]+)', line)
        if m:
            pins[m.group(1).lower()] = m.group(2)
    return pins

main_pins  = extract_pins("requirements.txt")
auth_pins  = extract_pins("requirements-auth.txt")
targets    = ["pyjwt[crypto]", "cryptography"]
ok = True
for pkg in targets:
    main_v = main_pins.get(pkg)
    auth_v = auth_pins.get(pkg)
    if main_v == auth_v:
        print(f"  {pkg}: {main_v} ✓ (identical)")
    else:
        print(f"  {pkg}: requirements.txt={main_v}  requirements-auth.txt={auth_v}  MISMATCH ✗")
        ok = False
if not ok:
    sys.exit(1)
PARITYEOF

echo ""
echo "=== All acceptance criteria satisfied. ==="
echo "Commit and push .github/workflows/ changes to open the PR."
