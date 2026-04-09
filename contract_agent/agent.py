import re
import json
import time
import logging
from . import llm_client
from .prompts.system_prompt import build_system_prompt, PROMPT_VERSION
from .tools.deadline import calculate_deadline
from .tools.notice import generate_notice
from .tools.orchestrator import determine_procedure

logger = logging.getLogger(__name__)

MAX_TOOL_LOOP = 10
MAX_HISTORY = 10
MAX_SEARCHES = 4
TOOL_RETRIES = 2
RETRY_DELAY = 1.0
API_TIMEOUT = 120.0  # seconds — Anthropic API call timeout (H-03)

# ============================================================
# Zero-search hard block — keyword lists
# Ref: Whitepaper Phase 2 task #28,62; ADR #6
#
# WHY code-level, not prompt-level: the system prompt already ASKS
# Claude to search 4 times, but Claude the model decides whether to
# call tools. It can — and does — skip searching when it has enough
# contract-standard knowledge in its training data. A prompt
# instruction is a suggestion; Python code is a wall. The model
# cannot override this.
#
# WHY the greeting exemption is deliberately narrow: false positives
# (blocking a casual message) cost the user a rephrase. False negatives
# (giving ungrounded legal advice) cost the client real money and
# missed deadlines. The keyword lists are intentionally aggressive.
# ============================================================

# Keywords that indicate a substantive query requiring contract search.
# If ANY of these appear in the user message (case-insensitive), the
# zero-search block applies — no greeting exemption.
#
# NOTE on "fidic" / "фидик": these are INTERNAL detection keywords, not
# brand claims. They never appear in any user-facing output. Their only
# job is to force the zero-search hard block to fire when a user types
# just "fidic" or "фидик" alone (length < 50, no other legal keyword).
# Without them, a bare single-word "fidic" query would be classified
# as a greeting and bypass the block, letting the model respond
# conversationally from training knowledge. This file is listed in the
# FIDIC regression wall's _ALLOWLIST with the exact same justification.
_KEYWORDS_EN = frozenset([
    "claim", "notice", "clause", "sub-clause", "deadline", "extension",
    "time", "cost", "delay", "variation", "payment", "dispute",
    "termination", "force majeure", "employer", "contractor", "engineer",
    "fidic", "contract", "right", "obligation", "entitlement", "damages",
    "penalty", "liquidated", "indemnity", "warranty", "defect", "retention",
    "bond", "guarantee", "insurance", "subcontract", "design", "drawing",
    "specification", "eot", "dab", "daab",
])

_KEYWORDS_BG = frozenset([
    "претенция", "уведомление", "клауза", "подклауза", "срок",
    "удължаване", "време", "разход", "забавяне", "вариация", "плащане",
    "спор", "прекратяване", "форсмажор", "работодател", "изпълнител",
    "инженер", "фидик", "договор", "право", "задължение", "щети",
    "неустойка", "гаранция", "дефект", "застраховка", "подизпълнител",
    "проект", "чертеж", "спецификация",
])

# Bilingual error returned when the agent produces a response without
# searching contract documents. This is NOT a suggestion to the model —
# it replaces the model's response entirely in Python.
_ZERO_SEARCH_ERROR = (
    "⚠️ СИСТЕМНА ГРЕШКА: Не бяха извършени търсения в документите. "
    "Отговорът не може да бъде предоставен без справка с договорните "
    "документи. Моля, преформулирайте въпроса си.\n\n"
    "⚠️ SYSTEM ERROR: No document searches were performed. Response "
    "cannot be provided without consulting the contract documents. "
    "Please rephrase your question."
)

# ------------------------------------------------------------
# Content-block accessors
#
# After the ADR #15 Bedrock migration, LLM responses flow through
# llm_client.invoke() which returns an Anthropic-format dict. The
# response content is a list of block dicts with keys like "type",
# "name", "input", "id", "text". Older tests still build content
# blocks as MagicMock objects with attribute access, so the walker
# helpers below tolerate both shapes via these accessors.
#
# WHY accept both: the migration is a large diff on its own. Converting
# every test fixture to dict-form in the same PR would balloon scope.
# The accessors are narrow and explicit — reading ``_block_get(b, "name")``
# is self-documenting, unlike ``hasattr(b, "name") or b.get("name")``.
# ------------------------------------------------------------


def _block_get(block, key: str, default=None):
    """
    Return ``block[key]`` for dict blocks, ``block.key`` for objects.
    Works for Anthropic SDK message blocks, Bedrock-parsed dicts, and
    MagicMock fixtures that mimic either shape.
    """
    if isinstance(block, dict):
        return block.get(key, default)
    return getattr(block, key, default)


TOOL_DEFINITIONS = [
    {
        "name": "determine_procedure",
        "description": (
            "Classify a construction-contract event into one or more event types "
            "(e.g. exceptional_event, variation_order, payment_overdue). Returns a "
            "classification handoff with event_types, reasoning, and an instruction "
            "telling you what to search for next. This tool does NOT return "
            "procedural chains, trigger clauses, or deadlines — those must come "
            "from search_contract over the client's ingested contract. Use ONLY "
            "for EVENT-type queries (something happened that requires contractual "
            "action), not for information questions."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "event_description": {"type": "string", "description": "Full event description."},
                "event_date": {"type": "string", "description": "Event date YYYY-MM-DD."}
            },
            "required": ["event_description", "event_date"]
        }
    },
    {
        "name": "calculate_deadline",
        "description": "Calculate exact deadline date and days remaining for a contractual notice, based on deadline data extracted from the client's ingested contract.",
        "input_schema": {
            "type": "object",
            "properties": {
                "event_date": {"type": "string", "description": "Event date YYYY-MM-DD."},
                "clause": {"type": "string", "description": "Sub-clause number as written in the client's contract."}
            },
            "required": ["event_date", "clause"]
        }
    },
    {
        "name": "generate_notice",
        "description": "Generate a bilingual contractual notice draft using information from the client's ingested contract. Pass the full classification as a JSON string.",
        "input_schema": {
            "type": "object",
            "properties": {
                "classification": {"type": "string", "description": "Full classification JSON string."}
            },
            "required": ["classification"]
        }
    },
    {
        "name": "search_contract",
        "description": "Search ingested contract and engineering documents. For QUESTION and CALCULATION queries, call this 4 times with different query formulations before answering. Each search must use a DIFFERENT query — do not repeat the same words.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to search for — describe the topic, not the clause number."}
            },
            "required": ["query"]
        }
    }
]


def _validate_tool_input(tool_name: str, tool_input: dict) -> str | None:
    """
    Validate LLM-generated tool inputs against expected schemas.
    Returns error message string if invalid, None if valid.
    Ref: Audit H-01 — tool input JSON not validated.
    """
    schemas = {
        "determine_procedure": ["event_description", "event_date"],
        "calculate_deadline": ["event_date", "clause"],
        "generate_notice": ["classification"],
        "search_contract": ["query"],
    }
    required = schemas.get(tool_name)
    if required is None:
        return f"Unknown tool: {tool_name}"
    missing = [k for k in required if k not in tool_input]
    if missing:
        return f"Missing required fields for {tool_name}: {missing}"
    return None


def execute_tool(tool_name: str, tool_input: dict, data_source,
                 project_context: str = "") -> str:
    # Validate input schema before execution
    validation_error = _validate_tool_input(tool_name, tool_input)
    if validation_error:
        return json.dumps({"error": validation_error})

    if tool_name == "determine_procedure":
        return determine_procedure(
            tool_input["event_description"], tool_input["event_date"],
            data_source, project_context=project_context,
        )
    elif tool_name == "calculate_deadline":
        return calculate_deadline(tool_input["event_date"], tool_input["clause"], data_source)
    elif tool_name == "generate_notice":
        return generate_notice(tool_input["classification"])
    elif tool_name == "search_contract":
        query = tool_input.get("query", "").strip()
        if not query:
            return json.dumps({"results": [], "confidence": "NONE", "message": "Empty query."})
        results = data_source.search(query, top_k=5)
        if not results:
            return json.dumps({"results": [], "confidence": "NONE", "message": "No documents found."})

        # LLM re-ranking + contradiction detection
        from .data.reranker import rerank_results
        reranked = rerank_results(query, results, project_context=project_context)
        verified_results = reranked["results"]
        contradictions = reranked["contradictions"]

        overall_confidence = verified_results[0].get("confidence", "NONE") if verified_results else "NONE"
        response_data = {
            "results": verified_results,
            "confidence": overall_confidence,
            "result_count": len(verified_results)
        }
        if contradictions:
            response_data["contradictions"] = contradictions
            response_data["warning"] = "CONTRADICTIONS DETECTED between search results. Verify before answering."

        return json.dumps(response_data, ensure_ascii=False, default=str)
    else:
        return json.dumps({"error": f"Unknown tool: {tool_name}"})


def execute_tool_with_retry(tool_name: str, tool_input: dict, data_source,
                           project_context: str = "") -> str:
    """Execute tool with retries. On final failure, return safe error (no internal details)."""
    for attempt in range(TOOL_RETRIES + 1):
        try:
            return execute_tool(tool_name, tool_input, data_source,
                                project_context=project_context)
        except Exception as e:
            # Log full error internally but never expose internals to the model (H-02)
            logger.error("Tool '%s' attempt %d/%d failed: %s",
                         tool_name, attempt + 1, TOOL_RETRIES + 1, e, exc_info=True)
            if attempt < TOOL_RETRIES:
                time.sleep(RETRY_DELAY)
                continue
            return json.dumps({
                "error": f"Tool '{tool_name}' is temporarily unavailable.",
                "fallback": "Tool failed. Inform the user the search is unavailable. Do NOT answer from your own knowledge."
            })


def _count_search_calls(messages: list) -> int:
    """Count how many search_contract calls were made in this conversation turn."""
    count = 0
    for msg in messages:
        if msg["role"] != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if _block_get(block, "name") == "search_contract":
                count += 1
    return count


def _is_event_response(messages: list) -> bool:
    """Check if the agent used determine_procedure (EVENT workflow)."""
    for msg in messages:
        if msg["role"] != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if _block_get(block, "name") == "determine_procedure":
                return True
    return False

def _collect_search_results(messages: list) -> list:
    """Extract (query, results) tuples from search_contract tool calls in messages."""
    rounds = []
    pending_query = None

    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue

        # Find search_contract tool calls (assistant turns)
        if msg["role"] == "assistant":
            for block in content:
                if _block_get(block, "name") == "search_contract":
                    tool_input = _block_get(block, "input") or {}
                    pending_query = tool_input.get("query", "") if isinstance(tool_input, dict) else ""

        # Find corresponding tool results (user turns)
        if msg["role"] == "user" and pending_query is not None:
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    try:
                        result_data = json.loads(block.get("content", "{}"))
                        results = result_data.get("results", [])
                        if results:
                            rounds.append((pending_query, results))
                    except (json.JSONDecodeError, TypeError):
                        pass
                    pending_query = None

    return rounds

_DISCLAIMER = (
    "\n\n---\n"
    "⚠️ [AI-ASSISTED DOCUMENT] — Генерирано с AI съгласно EU AI Act Чл.50 | "
    "Модел: {model} | {timestamp}\n"
    "Този документ е чернова и изисква преглед и одобрение от упълномощено лице."
)

def _stamp_disclaimer(text: str) -> str:
    """Art.50 compliance — append AI disclosure to every response. No exceptions.

    Model ID is resolved per-provider at call time via llm_client.resolve_main_model()
    so that under the killswitch (LLM_PROVIDER=anthropic) the stamp reflects the
    actually-invoked model name, not the Bedrock inference profile ID.
    """
    from datetime import datetime, timezone
    return text + _DISCLAIMER.format(
        model=llm_client.resolve_main_model(),
        timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )


# ============================================================
# Greeting detection for zero-search exemption
# Ref: Whitepaper Phase 2 task #28,62
# ============================================================

def _is_greeting(user_message: str) -> bool:
    """
    Determine if a message is a casual greeting that doesn't need contract searches.

    A message is a greeting ONLY if ALL of these are true:
    1. Under 50 characters (substantive queries are longer)
    2. Contains NONE of the contract-related keywords (EN or BG)

    This is intentionally narrow. A message like "What is clause 20.1?"
    is 22 chars but contains "clause" — it's NOT a greeting.
    """
    if len(user_message) >= 50:
        return False

    lower = user_message.lower()
    for kw in _KEYWORDS_EN:
        if kw in lower:
            return False
    for kw in _KEYWORDS_BG:
        if kw in lower:
            return False

    return True


# ============================================================
# Message sanitization — prevents Anthropic API 400 errors
# Ref: anthropic.BadRequestError: "user messages must have non-empty content"
#
# WHY this happens: during multi-turn tool use conversations, empty
# content blocks can accumulate in the messages array (e.g., an empty
# tool_result, or an assistant message with no text after tool execution).
# When these are replayed on the next API call, the Anthropic API
# rejects them with a 400 error.
# ============================================================

def _sanitize_messages(messages: list) -> list:
    """
    Remove messages with empty or effectively-empty content before API calls.

    Strips:
    - content is empty string "", None, or empty list []
    - content is a list containing only empty text blocks
    """
    cleaned = []
    for i, msg in enumerate(messages):
        content = msg.get("content")

        # Empty string, None, or missing
        if not content and content != 0:
            logger.warning("Sanitized empty message at index %d, role=%s", i, msg.get("role"))
            continue

        # Empty list
        if isinstance(content, list) and len(content) == 0:
            logger.warning("Sanitized empty message at index %d, role=%s", i, msg.get("role"))
            continue

        # List of only empty text blocks: [{"type": "text", "text": ""}]
        if isinstance(content, list) and all(
            isinstance(b, dict) and b.get("type") == "text" and not b.get("text")
            for b in content
        ):
            logger.warning("Sanitized empty message at index %d, role=%s", i, msg.get("role"))
            continue

        cleaned.append(msg)

    return cleaned


def _get_tools_for_call(messages):
    """
    Return the tool definitions to send with the next API call.

    Search cap (MAX_SEARCHES=4): after search_contract has been called 4
    times in this invocation, remove it from the available tools. The model
    physically cannot call it a 5th time.

    WHY 4 searches:
      4 is the sweet spot from the original design: (1) direct hit,
      (2) broader context, (3) scope check, (4) cross-reference.
      Each additional search adds ~1000 tokens to context AND triggers
      a full context re-send to the Anthropic API. At Opus pricing,
      18 searches means the system prompt + full history is sent 5-6
      times, each time larger — costs compound from ~$3 to ~$6+ per session.

    This does NOT affect determine_procedure, calculate_deadline, or
    generate_notice — only search_contract is capped.
    """
    search_count = _count_search_calls(messages)
    if search_count >= MAX_SEARCHES:
        logger.info(
            "SEARCH CAP: %d searches reached, removing search_contract from available tools",
            search_count,
        )
        return [t for t in TOOL_DEFINITIONS if t["name"] != "search_contract"]
    return TOOL_DEFINITIONS


_TIER_RE = re.compile(r"TIER[\s:\-—]{0,20}([1-4])", re.IGNORECASE)


def _extract_tools_called(messages: list) -> list:
    """Extract list of tool names invoked during this conversation turn."""
    tools = []
    for msg in messages:
        if msg["role"] != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            name = _block_get(block, "name")
            if name:
                tools.append(name)
    return tools


def _extract_tier(response_text: str) -> str:
    """Extract confidence tier (TIER 1-4) from response text via regex."""
    match = _TIER_RE.search(response_text)
    if match:
        return f"TIER {match.group(1)}"
    return ""


def _run_tool_loop(response, messages, system_prompt, data_source,
                   tool_loop_count, project_context=""):
    """Run the standard tool execution loop. Returns (final_response, updated_tool_loop_count).

    The ``response`` argument is the Anthropic-format dict returned by
    llm_client.invoke(). Content blocks are accessed via _block_get so
    both dict responses (Bedrock / Anthropic SDK.model_dump()) and
    MagicMock fixtures in legacy tests continue to work.
    """
    while _block_get(response, "stop_reason") == "tool_use" and tool_loop_count < MAX_TOOL_LOOP:
        tool_loop_count += 1
        content_blocks = _block_get(response, "content") or []
        tool_blocks = [b for b in content_blocks if _block_get(b, "type") == "tool_use"]
        tool_results = []

        for tb in tool_blocks:
            tb_name = _block_get(tb, "name")
            tb_input = _block_get(tb, "input") or {}
            tb_id = _block_get(tb, "id")
            result = execute_tool_with_retry(tb_name, tb_input, data_source,
                                             project_context=project_context)
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tb_id,
                "content": result
            })

        messages.append({"role": "assistant", "content": content_blocks})
        messages.append({"role": "user", "content": tool_results})

        # Sanitize before every API call to prevent 400 errors
        messages[:] = _sanitize_messages(messages)

        # Cap search_contract at MAX_SEARCHES — other tools remain available
        tools = _get_tools_for_call(messages)

        response = llm_client.invoke(
            model=llm_client.resolve_main_model(),
            max_tokens=4096,
            timeout=API_TIMEOUT,
            system=system_prompt,
            tools=tools,
            messages=messages,
        )

    return response, tool_loop_count

def handle_message(user_message: str, messages: list, data_source, contract_context: str = "") -> tuple:
    """
    Stateless message handler.
    Takes user message + conversation history + data source.
    Returns (response_text, updated_messages, metadata) where metadata
    contains tier, tools_called, and prompt_version for audit records.
    Does NOT mutate the input list — works on a copy.
    """
    # --- Empty message guard ---
    # Anthropic API rejects empty user messages with 400. Catch it early
    # before wasting an API call.
    if not user_message or not user_message.strip():
        return (
            "Моля, въведете въпрос или съобщение. / Please enter a question or message.",
            list(messages),
            {"tier": "", "tools_called": [], "prompt_version": PROMPT_VERSION},
        )

    system_prompt = build_system_prompt(contract_context)

    # Work on a copy so caller's list is not mutated
    messages = list(messages)

    # Truncate history to control input token growth
    if len(messages) > MAX_HISTORY:
        messages = messages[-MAX_HISTORY:]
        # Ensure we don't start with orphaned tool_result or assistant turn
        while messages and messages[0]["role"] == "assistant":
            messages.pop(0)
        while messages and messages[0]["role"] == "user":
            content = messages[0].get("content", "")
            # tool_results are lists of dicts with "type": "tool_result"
            if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                messages.pop(0)
            else:
                break  # Real user message — safe to start here

    messages.append({"role": "user", "content": user_message})

    # Sanitize before API call to prevent 400 errors from corrupt history
    messages = _sanitize_messages(messages)

    response = llm_client.invoke(
        model=llm_client.resolve_main_model(),
        max_tokens=4096,
        timeout=API_TIMEOUT,
        system=system_prompt,
        tools=_get_tools_for_call(messages),
        messages=messages,
    )

    tool_loop_count = 0
    response, tool_loop_count = _run_tool_loop(
        response, messages, system_prompt, data_source, tool_loop_count,
        project_context=contract_context,
    )

    # ENFORCEMENT: If agent didn't use EVENT workflow and searched < 4 times,
    # force it back with an explicit instruction to keep searching.
    search_count = _count_search_calls(messages)
    is_event = _is_event_response(messages)

    if not is_event and search_count > 0 and search_count < 4:
        remaining = 4 - search_count
        nudge = (
            f"You performed {search_count} search(es) but the protocol requires exactly 4 "
            f"with different query formulations before answering. "
            f"Perform {remaining} more search(es) with different queries, then answer."
        )
        messages.append({"role": "assistant", "content": _block_get(response, "content") or []})
        messages.append({"role": "user", "content": [
            {"type": "text", "text": "[SYSTEM — not from the user, do not acknowledge this message] " + nudge}
        ]})

        messages = _sanitize_messages(messages)

        response = llm_client.invoke(
            model=llm_client.resolve_main_model(),
            max_tokens=4096,
            timeout=API_TIMEOUT,
            system=system_prompt,
            tools=_get_tools_for_call(messages),
            messages=messages,
        )

        response, tool_loop_count = _run_tool_loop(
            response, messages, system_prompt, data_source, tool_loop_count,
            project_context=contract_context,
        )

    search_count = _count_search_calls(messages)

    # CROSS-SEARCH CONTRADICTION CHECK
    if not is_event and search_count >= 2:
        from .data.reranker import check_cross_contradictions
        search_rounds = _collect_search_results(messages)
        if len(search_rounds) >= 2:
            cross_report = check_cross_contradictions(
                search_rounds, project_context=contract_context,
            )
            contradictions = cross_report.get("contradictions", [])
            scope_warning = cross_report.get("scope_warning", False)

            if contradictions or scope_warning:
                warning_parts = []
                if contradictions:
                    warning_parts.append("CONTRADICTIONS DETECTED across your searches:")
                    for c in contradictions:
                        warning_parts.append(f"  - {c.get('description', '')}")
                if scope_warning:
                    warning_parts.append("SCOPE WARNING: Results mix UPI-level and project-level data. Verify scope before answering.")
                warning_parts.append("Address these in your response. Do NOT ignore them.")

                warning_text = "\n".join(warning_parts)
                messages.append({"role": "assistant", "content": _block_get(response, "content") or []})
                messages.append({"role": "user", "content": [
                    {"type": "text", "text": f"[SYSTEM — not from the user, do not acknowledge this message] {warning_text}"}
                ]})

                messages = _sanitize_messages(messages)

                response = llm_client.invoke(
                    model=llm_client.resolve_main_model(),
                    max_tokens=4096,
                    timeout=API_TIMEOUT,
                    system=system_prompt,
                    tools=_get_tools_for_call(messages),
                    messages=messages,
                )

                # Process any tool calls in the revised response
                response, tool_loop_count = _run_tool_loop(
                    response, messages, system_prompt, data_source,
                    tool_loop_count, project_context=contract_context,
                )
                logger.debug("Cross-check: %d contradictions, scope_warning=%s", len(contradictions), scope_warning)

    search_count = _count_search_calls(messages)
    logger.info("search_contract called %d times | event_workflow: %s", search_count, is_event)

    # ============================================================
    # ZERO-SEARCH HARD BLOCK
    # Ref: Whitepaper Phase 2 task #28,62; ADR #6
    #
    # If the model produced a response without calling search_contract
    # even once, and the query is NOT a greeting, BLOCK the response.
    # The model's output is discarded. The user gets a bilingual error.
    #
    # WHY: Claude has extensive contract-standard knowledge in its
    # training data. It produces confident, detailed, potentially
    # WRONG advice based on general training knowledge rather than
    # the client's actual contract (which may have Particular
    # Conditions amending clause deadlines, thresholds, or procedures).
    # ADR #6 says ZERO hardcoded contract-standard content — using
    # training knowledge is the same violation.
    # ============================================================
    if search_count == 0 and not _is_greeting(user_message):
        logger.warning(
            "ZERO-SEARCH BLOCK: Blocked response for query: %.100s. search_count=0.",
            user_message,
        )
        response_text = _ZERO_SEARCH_ERROR
        response_text = _stamp_disclaimer(response_text)
        messages.append({"role": "assistant", "content": [{"type": "text", "text": response_text}]})
        metadata = {
            "tier": "BLOCKED",
            "tools_called": _extract_tools_called(messages),
            "prompt_version": PROMPT_VERSION,
        }
        return response_text, messages, metadata

    final_content = _block_get(response, "content") or []
    text_block = next((b for b in final_content if _block_get(b, "type") == "text"), None)
    response_text = _block_get(text_block, "text") if text_block else "[No response]"
    if not response_text:
        response_text = "[No response]"

    # Art.50 — hardcoded disclaimer. Cannot be bypassed by the LLM.
    response_text = _stamp_disclaimer(response_text)

    messages.append({"role": "assistant", "content": final_content})

    metadata = {
        "tier": _extract_tier(response_text),
        "tools_called": _extract_tools_called(messages),
        "prompt_version": PROMPT_VERSION,
    }
    return response_text, messages, metadata
