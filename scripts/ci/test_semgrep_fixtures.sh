#!/usr/bin/env bash
# T142 Pass-2 T-Q-11 — run semgrep --test against every fixture file
# under .github/semgrep-rules/tests/.
#
# semgrep --test mode pairs ONE rule file with ONE test file by basename
# convention. To exercise 5 separate rule fixtures against the unified
# governium.yaml rule file we invoke semgrep --test once per fixture
# file. Each fixture asserts (a) the rule fires on tagged offender
# lines, (b) the rule does NOT fire on tagged OK lines.
#
# Rule 1 (governium-dec031-brand-literal) fixture is INTENTIONALLY
# OMITTED: that rule detects a literal brand string (the rule name
# encodes which one — see governium.yaml rule 1 body), so the fixture
# file would itself trip the brand-wall in
# tests/test_no_branded_project_reference_in_repo. T-Q-11-r1 is a
# follow-up backend-engineer task to extend the wall's _ALLOWLIST
# for the fixture path before adding the rule-1 fixture.
#
# Exit codes: 0 = all fixtures pass; 1 = at least one fixture failed.
set -euo pipefail

cd "$(dirname "$0")/../.."

CONFIG=".github/semgrep-rules/governium.yaml"
TESTS_DIR=".github/semgrep-rules/tests"

if [ ! -f "$CONFIG" ]; then
    echo "::error::semgrep rule config not found at $CONFIG"
    exit 1
fi

if [ ! -d "$TESTS_DIR" ]; then
    echo "::error::semgrep test fixtures directory not found at $TESTS_DIR"
    exit 1
fi

fixtures=("$TESTS_DIR"/*.py)
if [ "${#fixtures[@]}" -eq 0 ] || [ ! -e "${fixtures[0]}" ]; then
    echo "::error::no semgrep fixture files found in $TESTS_DIR"
    exit 1
fi

fail_count=0
pass_count=0
for fixture in "${fixtures[@]}"; do
    echo "=== Testing $fixture ==="
    if semgrep --test --config="$CONFIG" "$fixture" >/dev/null 2>&1; then
        pass_count=$((pass_count + 1))
        echo "  PASS"
    else
        fail_count=$((fail_count + 1))
        echo "  FAIL — re-running with output:"
        semgrep --test --config="$CONFIG" "$fixture" || true
    fi
done

echo ""
echo "===================="
echo "semgrep fixtures: $pass_count passed, $fail_count failed"
echo "===================="

if [ "$fail_count" -gt 0 ]; then
    exit 1
fi
exit 0
