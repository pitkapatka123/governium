# ============================================================
# Governium — System Prompt Loader
# Ref: Whitepaper #77 (YAML + semantic versioning), DEC-019
#
# WHY YAML, not Python f-string:
#   The system prompt is a behavioral contract, not code. Storing it
#   in YAML makes it git-tracked with clean diffs, easy to review in
#   PRs, and versioned independently of code changes. Every edit to
#   the prompt has an audit trail.
#
# WHY contract_context is injected at runtime:
#   Multi-tenant. Each tenant has a different project (different parties,
#   thresholds, contract type). In production, contract_context comes
#   from DynamoDB (PK=TENANT#{tenant_id}, SK=CONFIG#book_context).
#   In local dev mode there is no fixture file — the local REPL passes
#   an empty string and build_system_prompt() falls through to a
#   no-project-context path. The legacy local_context.yaml fixture was
#   deleted in Phase A (commit 7114cb8); the load_local_context() wrapper
#   that read it was removed in Phase B (commit f02a6b8).
# ============================================================

import os
import yaml
from ..config import today_iso, today_bg

_PROMPT_DIR = os.path.dirname(__file__)


def _load_yaml(filename):
    """Load a YAML file from the prompts directory."""
    path = os.path.join(_PROMPT_DIR, filename)
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


# Load prompt data at module level (once, not per request)
_PROMPT_DATA = _load_yaml("system_prompt.yaml")

# Validate YAML schema (M-04: prevent runtime crashes from corrupted YAML)
_REQUIRED_SECTIONS = {"identity", "knowledge_boundary", "language", "tools", "accuracy", "error_handling", "zut_rules"}
_missing = _REQUIRED_SECTIONS - set(_PROMPT_DATA.get("sections", {}).keys())
if _missing:
    raise RuntimeError(f"system_prompt.yaml missing required sections: {_missing}")
if "version" not in _PROMPT_DATA:
    raise RuntimeError("system_prompt.yaml missing 'version' field")

# Exposed for tests and audit trail (whitepaper #77)
PROMPT_VERSION = _PROMPT_DATA["version"]


def build_system_prompt(contract_context: str = "") -> str:
    """
    Assemble the system prompt from YAML sections + runtime variables.

    Args:
        contract_context: Tenant-specific project context.
            - Production: from DynamoDB tenant config
            - Local dev: empty string (no fixture file in this mode)
            - Empty string: agent works solely from search results
    """
    date_iso = today_iso()
    date_bg = today_bg()
    sections = _PROMPT_DATA["sections"]

    if not contract_context:
        context_block = (
            "No project-specific context loaded. You will work solely "
            "from search results over ingested documents."
        )
    else:
        context_block = contract_context

    return f"""
<identity>
{sections['identity'].strip()}
Today: {date_iso} ({date_bg}).
Prompt version: {PROMPT_VERSION}
</identity>

<knowledge_boundary>
{sections['knowledge_boundary'].strip()}
</knowledge_boundary>

<language>
{sections['language'].strip()}
Bulgarian dates: DD.MM.YYYY (today is {date_bg})
</language>

<contract_context>
{context_block}
</contract_context>

<tools>
{sections['tools'].strip()}
</tools>

<accuracy>
{sections['accuracy'].strip()}
</accuracy>

<error_handling>
{sections['error_handling'].strip()}
</error_handling>

<zut_rules>
{sections['zut_rules'].strip()}
</zut_rules>
"""
