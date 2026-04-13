import re
import json
import time
import hashlib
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
# DEC-051: per-turn cap on external case-law searches. Independent of
# MAX_SEARCHES. Worst case is 4 internal search_contract + 3 external
# search_external_case_law = 7 tool calls per user turn. The two caps
# are enforced in separate helpers so a future change to one does not
# accidentally affect the other.
MAX_EXTERNAL_SEARCHES = 3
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

# ============================================================
# Case-law question detection (DEC-062)
#
# DEC-062: Sonnet classification replaces DEC-049 keyword matching.
# The escalation gate for search_external_case_law now uses an
# isolated Sonnet call to classify whether the user's question
# would benefit from external legal database search. This is
# language-agnostic (works for EN, BG, AR, ZH, etc.) and
# eliminates the false-positive problem with substring matching
# (e.g. "court yard" matching "court").
#
# The call is isolated (no conversation history/system prompt/
# tool results), fires only after conditions 1,2,4,5 pass in
# _should_offer_external_search(), and fails closed on error.
# ============================================================

# S02-AC: per-turn classifier cache. The Sonnet classifier is called
# twice per turn (once in _get_tools_for_call, once in the dispatcher
# re-check via _should_offer_external_search). Caching avoids the
# second LLM call. Cleared at the start of each handle_message turn.
_classifier_cache: dict[str, bool] = {}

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
    },
    {
        "name": "search_external_case_law",
        "description": (
            "Search public legal databases for construction-contract case "
            "law, international engineering precedent, and tribunal awards. "
            "Covers UK courts (EWHC, EWCA, UKSC), EU legislation and CJEU "
            "decisions, UK legislation, and international investment "
            "arbitration (ICSID, UNCITRAL). ONLY use this tool when the "
            "client's own ingested contract does not answer the question "
            "and the question is about case law or precedent rather than "
            "the client's specific contract. This tool is only available "
            "on the current turn when the system's escalation gate has "
            "decided it is needed — if it is not in your tool list, it is "
            "not available."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Case-law search query. Describe the legal issue "
                        "in your own words; the system will translate to "
                        "English and scrub PII before querying external "
                        "databases."
                    ),
                }
            },
            "required": ["query"],
        },
    },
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
        "search_external_case_law": ["query"],
    }
    required = schemas.get(tool_name)
    if required is None:
        return f"Unknown tool: {tool_name}"
    missing = [k for k in required if k not in tool_input]
    if missing:
        return f"Missing required fields for {tool_name}: {missing}"
    return None


def execute_tool(tool_name: str, tool_input: dict, data_source,
                 project_context: str = "",
                 tenant_id: str = "",
                 session_id: str = "",
                 messages: list | None = None,
                 user_message: str = "") -> str:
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
    elif tool_name == "search_external_case_law":
        # P0-2 audit fix (Security S02): re-enforce the 5-condition
        # DEC-047 escalation gate HERE, at the dispatcher, before
        # calling into the router. The gate is ALSO enforced at tool
        # list construction time (_get_tools_for_call) — this is
        # defense-in-depth. If a compromised prompt or a malicious
        # tool_use block smuggled past _get_tools_for_call reaches
        # execute_tool, we refuse it without firing the router.
        #
        # Why check here instead of relying on _get_tools_for_call:
        # the tool list filter drops search_external_case_law from
        # the tools parameter sent on the NEXT Bedrock call, but
        # that does not stop a tool_use block that is ALREADY in
        # the current response from being dispatched. A prompt
        # injection that successfully coerces Opus into emitting a
        # tool_use block for search_external_case_law on a turn
        # where the gate should have been closed would otherwise
        # reach the router unchecked. The router's killswitch and
        # budget counters would still fire, but the 5-condition
        # gate contract would be broken.
        if not _should_offer_external_search(messages or [], user_message or ""):
            logger.warning(
                "search_external_case_law invoked but escalation gate "
                "is closed (possible prompt-injection smuggling). "
                "Rejecting without calling the router."
            )
            from .data.external.types import STATUS_GATE_CLOSED
            # Cycle-2 P2-1 (R04): include the ``query_en`` field so
            # the dispatcher's gate-closed payload matches the schema
            # the router's own _build_tool_response uses. Without it,
            # a downstream consumer or test that compares the gate-
            # closed path to the other router responses trips on the
            # missing key. We don't translate the query here — the
            # gate refused BEFORE we did any work — so we forward
            # whatever the caller put in tool_input["query"] as-is.
            return json.dumps({
                "status": STATUS_GATE_CLOSED,
                "query_en": tool_input.get("query", ""),
                "results": [],
                "result_count": 0,
                "providers_queried": [],
                "providers_succeeded": [],
                "providers_failed": [],
                "providers_skipped": [],
                "cache_hit": False,
                "warning": (
                    "External case-law search is not available for this "
                    "turn. Do not retry."
                ),
            }, ensure_ascii=False)

        # DEC-053: lazy import of the external search router so
        # `import contract_agent.agent` does not transitively import
        # urllib3, xml.etree, or the provider modules. Cold-start
        # preservation — the first external search call pays the
        # ~200ms import cost; every warm call inside the same Lambda
        # container is free.
        query = tool_input.get("query", "").strip()
        if not query:
            return json.dumps({
                "status": "ok",
                "results": [],
                "result_count": 0,
                "providers_queried": [],
                "providers_succeeded": [],
                "providers_failed": [],
                "providers_skipped": [],
                "cache_hit": False,
                "warning": "Empty external search query — nothing to do.",
            })
        from .data.external.router import search_external
        response_data = search_external(
            tenant_id=tenant_id or "",
            query=query,
            session_id=session_id or "",
        )
        return json.dumps(response_data, ensure_ascii=False, default=str)
    else:
        return json.dumps({"error": f"Unknown tool: {tool_name}"})


def execute_tool_with_retry(tool_name: str, tool_input: dict, data_source,
                           project_context: str = "",
                           tenant_id: str = "",
                           session_id: str = "",
                           messages: list | None = None,
                           user_message: str = "") -> str:
    """Execute tool with retries. On final failure, return safe error (no internal details)."""
    for attempt in range(TOOL_RETRIES + 1):
        try:
            return execute_tool(
                tool_name, tool_input, data_source,
                project_context=project_context,
                tenant_id=tenant_id,
                session_id=session_id,
                messages=messages,
                user_message=user_message,
            )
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

# D-C4: When the response contains citations from the external case-law
# search layer, the Art.50 stamp is widened to reflect that the final
# text draws on TWO distinct source types:
#   1. AI-assisted commentary over the client's own documents
#   2. Authoritative citations from public legal databases
# The disclaimer text names both so the reader knows which paragraphs
# are AI synthesis vs which are verbatim external citations. The
# per-provider model resolution via llm_client.resolve_main_model()
# is preserved verbatim per DEC-039 — under the killswitch the stamp
# still shows the actually-invoked model ID.
_DISCLAIMER_WITH_EXTERNAL = (
    "\n\n---\n"
    "⚠️ [AI-ASSISTED DOCUMENT WITH EXTERNAL LEGAL CITATIONS] — "
    "Генерирано с AI съгласно EU AI Act Чл.50 | "
    "Модел: {model} | {timestamp}\n"
    "Този отговор съчетава AI-асистиран коментар върху документите на клиента "
    "с цитати от публични правни бази данни. Цитатите (имена на дела, "
    "препратки, публично достъпни статути) произхождат от външни източници и "
    "не са продукт на AI. Документът е чернова и изисква преглед и одобрение "
    "от упълномощено лице."
)

def _stamp_disclaimer(text: str, includes_external_citations: bool = False) -> str:
    """Art.50 compliance — append AI disclosure to every response. No exceptions.

    Model ID is resolved per-provider at call time via llm_client.resolve_main_model()
    so that under the killswitch (LLM_PROVIDER=anthropic) the stamp reflects the
    actually-invoked model name, not the Bedrock inference profile ID (DEC-039).

    D-C4: when ``includes_external_citations`` is True the stamp text is
    widened to name both sources (AI-assisted commentary + external
    case-law citations). This does not change the model-resolution
    contract — the {model} field still calls resolve_main_model().
    """
    from datetime import datetime, timezone
    template = (
        _DISCLAIMER_WITH_EXTERNAL if includes_external_citations
        else _DISCLAIMER
    )
    return text + template.format(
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


# ============================================================
# External case-law escalation gate (DEC-047, DEC-048, DEC-062)
# DEC-049 keyword matching superseded by DEC-062 Sonnet classifier.
# ============================================================

_CONFIDENCE_ORDER = {"NONE": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}
_CONFIDENCE_REVERSE = {v: k for k, v in _CONFIDENCE_ORDER.items()}


def _max_confidence_seen(messages: list) -> str:
    """
    Walk tool_result blocks from search_contract calls in the
    conversation and return the MAXIMUM confidence label observed.
    Returns "NONE" when no search results have been captured yet.

    DEC-048: the escalation gate reads the existing
    ``search_contract`` result's ``confidence`` field — no schema
    change. The walker pairs assistant search_contract tool_use
    blocks with the subsequent user tool_result blocks by tool_use_id
    and parses the JSON content to extract ``confidence``.

    Confidence labels (matches contract_agent.data.reranker):
        HIGH > MEDIUM > LOW > NONE
    """
    # Build a map of tool_use_id -> tool_name for search_contract calls.
    search_ids: set[str] = set()
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if _block_get(block, "name") == "search_contract":
                tu_id = _block_get(block, "id")
                if tu_id:
                    search_ids.add(tu_id)

    # Walk tool_result blocks and collect confidence labels for those ids.
    best = 0
    saw_any = False
    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool_result":
                continue
            if block.get("tool_use_id") not in search_ids:
                continue
            raw = block.get("content", "{}")
            try:
                data = json.loads(raw) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, TypeError):
                continue
            conf = (data or {}).get("confidence", "NONE") if isinstance(data, dict) else "NONE"
            if conf not in _CONFIDENCE_ORDER:
                continue
            saw_any = True
            val = _CONFIDENCE_ORDER[conf]
            if val > best:
                best = val

    if not saw_any:
        return "NONE"
    return _CONFIDENCE_REVERSE[best]


_CASE_LAW_CLASSIFIER_SYSTEM = (
    "You are a query classifier for a construction contract analysis system.\n"
    "\n"
    "The system has access to external legal databases containing:\n"
    "- Court decisions, judgments, and rulings (UK, EU)\n"
    "- Arbitration awards (ICC, ICSID, commercial, construction)\n"
    "- Legal precedents and case law\n"
    "- Legislation and statutory provisions\n"
    "- Investment treaty disputes\n"
    "- Construction dispute tribunal decisions\n"
    "\n"
    "Does the user's message ask a question that would benefit from "
    "searching these external legal databases?\n"
    "\n"
    'Answer ONLY "yes" or "no".\n'
    "\n"
    'Answer "yes" if the user is asking about:\n'
    "- Legal precedents or how courts/tribunals have ruled on similar issues\n"
    "- Specific court cases, arbitration awards, or tribunal decisions\n"
    "- How legislation or regulations apply to a contractual situation\n"
    "- Dispute resolution outcomes or legal interpretations\n"
    "- Comparisons between their contract terms and established legal "
    "standards\n"
    "\n"
    'Answer "no" if the user is asking about:\n'
    "- The contents of their own uploaded contract documents\n"
    "- Deadline calculations or contract clause explanations\n"
    "- General contract management questions\n"
    "- Document summaries or comparisons\n"
    "- Anything that can be answered from the client's own ingested documents"
)


def _is_case_law_question_llm(user_message: str) -> bool:
    """
    DEC-062: Sonnet classification replaces DEC-049 keyword matching.
    The call is isolated (no conversation history/system prompt/tool results),
    fires only after conditions 1,2,4,5 pass, and fails closed on error.

    Makes a standalone, isolated Sonnet call via llm_client.invoke().
    Sends ONLY the user's latest message -- NO conversation history,
    NO system prompt from the agent, NO tool results.

    On ANY exception (timeout, API error, parse error): returns False
    (fail-closed).
    """
    if not user_message:
        return False

    # S02-AC: check per-turn cache before making the LLM call.
    # S01-SEC: use hashlib.sha256 instead of hash() — hash() is not
    # collision-resistant and varies across Python sessions (PYTHONHASHSEED).
    cache_key = hashlib.sha256(user_message.encode()).hexdigest()
    if cache_key in _classifier_cache:
        return _classifier_cache[cache_key]

    # S01-AC: truncate to first 500 characters before sending to the
    # Sonnet classifier. This bounds the prompt injection surface --
    # an attacker-crafted message longer than 500 chars cannot inject
    # arbitrary instructions past the truncation point.
    truncated = user_message[:500]
    try:
        response = llm_client.invoke(
            model=llm_client.resolve_classifier_model(),
            system=_CASE_LAW_CLASSIFIER_SYSTEM,
            messages=[{"role": "user", "content": truncated}],
            max_tokens=8,
            temperature=0.0,
            timeout=3.0,
        )
        content = response.get("content") or []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text", "").strip().lower()
                result = text.startswith("yes")
                logger.info(
                    "DEC-062 case-law classifier: %s for message length %d",
                    result, len(user_message),
                )
                _classifier_cache[cache_key] = result
                return result
        # No text block found -- fail closed
        logger.info(
            "DEC-062 case-law classifier: no text block in response for "
            "message length %d", len(user_message),
        )
        _classifier_cache[cache_key] = False
        return False
    except Exception as e:
        logger.warning(
            "DEC-062 case-law classifier failed (fail-closed): %s", e,
        )
        _classifier_cache[cache_key] = False
        return False


def _count_external_calls(messages: list) -> int:
    """
    DEC-051: mirror of _count_search_calls for the external tool.
    Returns how many ``search_external_case_law`` tool_use blocks
    appear in assistant messages for this turn.
    """
    count = 0
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if _block_get(block, "name") == "search_external_case_law":
                count += 1
    return count


def _has_successful_external_results(messages: list) -> bool:
    """
    D-C4: return True iff at least one search_external_case_law call
    on this turn produced a successful result set. "Successful" means
    the router returned status ``ok`` or ``cache_hit`` AND result_count > 0.

    Used by the Art.50 stamp to decide between the narrow AI-only
    disclaimer and the wider disclaimer that also names external
    citations. A failed external search (all_providers_failed,
    budget_exhausted, disabled, not_opted_in) does NOT widen the
    stamp — no citations were produced, so the narrower disclosure
    is accurate.
    """
    external_ids: set[str] = set()
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if _block_get(block, "name") == "search_external_case_law":
                tu_id = _block_get(block, "id")
                if tu_id:
                    external_ids.add(tu_id)

    if not external_ids:
        return False

    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "tool_result":
                continue
            if block.get("tool_use_id") not in external_ids:
                continue
            raw = block.get("content", "{}")
            try:
                data = json.loads(raw) if isinstance(raw, str) else raw
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get("status") in ("ok", "cache_hit") and int(data.get("result_count", 0) or 0) > 0:
                return True
    return False


def _any_external_provider_enabled() -> bool:
    """
    Cheap check: is at least ONE per-provider killswitch enabled?
    When all 5 are disabled the external tool is useless so the gate
    drops it. Mirrors the decision logic in the router so the gate
    and the router agree on reality.
    """
    from . import config
    defaults = {
        "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED": "true",
        "EXTERNAL_PROVIDER_EURLEX_ENABLED": "true",
        "EXTERNAL_PROVIDER_UK_LEGISLATION_ENABLED": "true",
        "EXTERNAL_PROVIDER_UNCTAD_ENABLED": "true",
        "EXTERNAL_PROVIDER_WORLDBANK_ENABLED": "false",
    }
    import os
    for env_name, default in defaults.items():
        raw = getattr(config, env_name, None)
        if raw is None:
            raw = os.environ.get(env_name, default)
        if str(raw).strip().lower() in ("true", "1", "yes", "on"):
            return True
    return False


def _should_offer_external_search(
    messages: list, user_message: str
) -> bool:
    """
    DEC-047: the 5-condition gate for exposing search_external_case_law
    in the tool list. All five must be true:

      1. ``_count_search_calls(messages) >= 2`` — the agent has
         already done at least two internal searches this turn.
      2. ``_max_confidence_seen(messages)`` is LOW or NONE — the
         internal search did not find a high-confidence answer.
      3. ``_is_case_law_question_llm(user_message)`` is True — a
         Sonnet classifier determines the question would benefit
         from external legal database search (DEC-062, supersedes
         DEC-049 keyword matching).
      4. ``config.EXTERNAL_SEARCH_ENABLED`` is truthy — the master
         killswitch permits external search.
      5. At least one per-provider killswitch is enabled.

    All five conditions are enforced AT the gate, not inside the
    router. Reason: the tool is dropped from the tool list entirely
    when the gate says no, which prevents the model from seeing a
    tool it cannot use (no audit-log pollution, no "not-yet" error
    round-trips, no token waste).

    The Sonnet call (condition 3) fires ONLY after conditions 1, 2,
    4, and 5 have already passed -- this preserves the short-circuit
    evaluation order so the LLM call is never made when it would be
    wasted. Conditions 4, 5 are cheap env-var checks placed BEFORE
    the Sonnet call to avoid paying for an LLM call when the master
    or per-provider killswitch is off.
    """
    from . import config
    import os

    # Condition 1: at least 2 internal searches
    if _count_search_calls(messages) < 2:
        return False

    # Condition 2: best confidence is LOW or NONE
    max_conf = _max_confidence_seen(messages)
    if max_conf not in ("NONE", "LOW"):
        return False

    # Condition 4: master killswitch (checked before Sonnet to save
    # cost when master is off -- reordered from original DEC-047 spec
    # where this was condition 4 but placed after keyword check;
    # now placed before the Sonnet call since the Sonnet call costs
    # money and the killswitch check is free)
    master = getattr(config, "EXTERNAL_SEARCH_ENABLED", None)
    if master is None:
        master = os.environ.get("EXTERNAL_SEARCH_ENABLED", "true")
    if str(master).strip().lower() not in ("true", "1", "yes", "on"):
        return False

    # Condition 5: at least one provider enabled (also free check)
    if not _any_external_provider_enabled():
        return False

    # Condition 3: Sonnet classifier (DEC-062, supersedes DEC-049)
    # Placed LAST because it is the most expensive check (LLM call).
    # Conditions 1, 2, 4, 5 all short-circuit before this.
    if not _is_case_law_question_llm(user_message):
        return False

    return True


def _get_tools_for_call(messages, user_message: str = ""):
    """
    Return the tool definitions to send with the next API call.

    Two independent caps:

    1. Search cap (MAX_SEARCHES=4): after search_contract has been
       called 4 times, remove it from the available tools.

       WHY 4 searches:
         4 is the sweet spot from the original design: (1) direct hit,
         (2) broader context, (3) scope check, (4) cross-reference.
         Each additional search adds ~1000 tokens to context AND
         triggers a full context re-send to the Anthropic API. At
         Opus pricing, 18 searches means the system prompt + full
         history is sent 5-6 times, each time larger — costs compound
         from ~$3 to ~$6+ per session.

    2. External case-law escalation (DEC-047): the
       search_external_case_law tool is DROPPED from the tool list
       unless _should_offer_external_search returns True. It is
       also dropped once MAX_EXTERNAL_SEARCHES external calls have
       been made on this turn (DEC-051).

    Caps are independent: hitting the search cap does not disable
    the external tool, and vice versa. Both can fire in the same
    turn — worst case: 4 internal + 3 external = 7 tool calls.

    The ``user_message`` argument is passed through from the call
    site so the escalation gate's Sonnet classifier (DEC-062) can
    inspect the query. When called from legacy test fixtures that do
    not pass user_message, the gate falls through to False (no
    external tool exposed) which is the safe default.

    This does NOT affect determine_procedure, calculate_deadline, or
    generate_notice — only search_contract and
    search_external_case_law are capped.
    """
    tools = list(TOOL_DEFINITIONS)

    # Internal search cap (MAX_SEARCHES=4)
    search_count = _count_search_calls(messages)
    if search_count >= MAX_SEARCHES:
        logger.info(
            "SEARCH CAP: %d searches reached, removing search_contract "
            "from available tools",
            search_count,
        )
        tools = [t for t in tools if t["name"] != "search_contract"]

    # External escalation gate + per-turn external cap (DEC-047, DEC-051)
    external_count = _count_external_calls(messages)
    if external_count >= MAX_EXTERNAL_SEARCHES:
        logger.info(
            "EXTERNAL SEARCH CAP: %d external calls reached, removing "
            "search_external_case_law from available tools",
            external_count,
        )
        tools = [t for t in tools if t["name"] != "search_external_case_law"]
    elif not _should_offer_external_search(messages, user_message):
        tools = [t for t in tools if t["name"] != "search_external_case_law"]

    return tools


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
                   tool_loop_count, project_context="",
                   user_message: str = "",
                   tenant_id: str = "",
                   session_id: str = ""):
    """Run the standard tool execution loop. Returns (final_response, updated_tool_loop_count).

    The ``response`` argument is the Anthropic-format dict returned by
    llm_client.invoke(). Content blocks are accessed via _block_get so
    both dict responses (Bedrock / Anthropic SDK.model_dump()) and
    MagicMock fixtures in legacy tests continue to work.

    ``user_message`` is threaded through so _get_tools_for_call can
    consult the escalation gate. ``tenant_id`` and ``session_id`` are
    threaded through so search_external_case_law can be routed to the
    external router with the correct tenant scope and budget counter.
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
            # P0-2: pass messages + user_message to the dispatcher so
            # the search_external_case_law branch can re-check the
            # escalation gate before firing the router.
            result = execute_tool_with_retry(
                tb_name, tb_input, data_source,
                project_context=project_context,
                tenant_id=tenant_id,
                session_id=session_id,
                messages=messages,
                user_message=user_message,
            )
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tb_id,
                "content": result
            })

        messages.append({"role": "assistant", "content": content_blocks})
        messages.append({"role": "user", "content": tool_results})

        # Sanitize before every API call to prevent 400 errors
        messages[:] = _sanitize_messages(messages)

        # Cap search_contract at MAX_SEARCHES, filter external tool via escalation gate
        tools = _get_tools_for_call(messages, user_message)

        response = llm_client.invoke(
            model=llm_client.resolve_main_model(),
            max_tokens=4096,
            timeout=API_TIMEOUT,
            system=system_prompt,
            tools=tools,
            messages=messages,
        )

    return response, tool_loop_count

def handle_message(user_message: str, messages: list, data_source,
                   contract_context: str = "",
                   tenant_id: str = "",
                   session_id: str = "") -> tuple:
    """
    Stateless message handler.
    Takes user message + conversation history + data source.
    Returns (response_text, updated_messages, metadata) where metadata
    contains tier, tools_called, and prompt_version for audit records.
    Does NOT mutate the input list — works on a copy.

    Phase C: ``tenant_id`` and ``session_id`` are threaded through so the
    external case-law search tool can route tenant-scoped cache keys and
    budget counters. Both default to empty strings for legacy test
    fixtures — the external router treats empty tenant_id as a sentinel
    and returns not_opted_in without doing any DynamoDB work.
    """
    # S02-AC: clear the per-turn classifier cache at the start of each
    # new user turn so stale results from a previous turn don't leak.
    _classifier_cache.clear()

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
        tools=_get_tools_for_call(messages, user_message),
        messages=messages,
    )

    tool_loop_count = 0
    response, tool_loop_count = _run_tool_loop(
        response, messages, system_prompt, data_source, tool_loop_count,
        project_context=contract_context,
        user_message=user_message,
        tenant_id=tenant_id,
        session_id=session_id,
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
            tools=_get_tools_for_call(messages, user_message),
            messages=messages,
        )

        response, tool_loop_count = _run_tool_loop(
            response, messages, system_prompt, data_source, tool_loop_count,
            project_context=contract_context,
            user_message=user_message,
            tenant_id=tenant_id,
            session_id=session_id,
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
                    tools=_get_tools_for_call(messages, user_message),
                    messages=messages,
                )

                # Process any tool calls in the revised response
                response, tool_loop_count = _run_tool_loop(
                    response, messages, system_prompt, data_source,
                    tool_loop_count, project_context=contract_context,
                    user_message=user_message,
                    tenant_id=tenant_id,
                    session_id=session_id,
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
        # Blocked responses by definition did not produce external
        # citations — the block fires before any tool call — so the
        # narrow disclaimer is the right one.
        response_text = _stamp_disclaimer(response_text, includes_external_citations=False)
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
    # D-C4: widen the disclaimer when this turn produced external citations.
    includes_external = _has_successful_external_results(messages)
    response_text = _stamp_disclaimer(
        response_text, includes_external_citations=includes_external,
    )

    messages.append({"role": "assistant", "content": final_content})

    metadata = {
        "tier": _extract_tier(response_text),
        "tools_called": _extract_tools_called(messages),
        "prompt_version": PROMPT_VERSION,
    }
    return response_text, messages, metadata
