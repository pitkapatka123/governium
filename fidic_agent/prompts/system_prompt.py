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
#   In local dev, it comes from local_context.yaml.
#
# WHY local_context.yaml exists:
#   Developers need project context to test the agent locally, but that
#   context must NOT be baked into the system prompt (multi-tenant
#   violation). local_context.yaml provides it for dev mode only.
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
            - Local dev: from load_local_context()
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


def load_local_context() -> str:
    """
    Load local development contract context from local_context.yaml.

    Returns the contract_context string for injection into the prompt.
    Returns empty string if the file is missing (agent works without
    project context, relying solely on search results).
    """
    try:
        data = _load_yaml("local_context.yaml")
        return data.get("contract_context", "")
    except FileNotFoundError:
        return ""
