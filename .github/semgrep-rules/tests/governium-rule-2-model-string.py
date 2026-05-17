# T142 Pass-2 T-Q-11 — semgrep fixture for rule 2:
# governium-dec021-hardcoded-model-string
#
# Lines tagged with the rule annotation should fire; lines tagged
# OK should not.
# Run via: semgrep --test --config=.github/semgrep-rules/governium.yaml \
#   .github/semgrep-rules/tests/governium-rule-2-model-string.py

# Hardcoded model strings — should be detected by rule 2.

# ruleid: governium-dec021-hardcoded-model-string
MODEL = "claude-opus-4-7"

# ruleid: governium-dec021-hardcoded-model-string
ALSO_MODEL = "eu.anthropic.claude-sonnet-4-6"

# ruleid: governium-dec021-hardcoded-model-string
ANOTHER = "anthropic.claude-haiku-3-5"

# ruleid: governium-dec021-hardcoded-model-string
SHORTEST = "claude-3-haiku-20240307"

# Not a model string — should NOT match.

# ok: governium-dec021-hardcoded-model-string
GREETING = "hello, world"

# ok: governium-dec021-hardcoded-model-string
PROVIDER_KEY = "ANTHROPIC_API_KEY"

# ok: governium-dec021-hardcoded-model-string
FILENAME = "config.py"
