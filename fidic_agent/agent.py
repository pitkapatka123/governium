import json
import time
import anthropic
from .config import MAIN_MODEL, API_KEY
from .prompts.system_prompt import build_system_prompt
from .tools.deadline import calculate_deadline
from .tools.notice import generate_notice
from .tools.orchestrator import determine_procedure

MAX_TOOL_LOOP = 10
MAX_HISTORY = 10
TOOL_RETRIES = 2
RETRY_DELAY = 1.0

# Module-level client — reuses connection pool across requests (important on Lambda)
_client = None

def _get_client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=API_KEY)
    return _client


TOOL_DEFINITIONS = [
    {
        "name": "determine_procedure",
        "description": "Analyze event and determine which FIDIC procedural chains apply. Use ONLY for EVENT type queries — when something happened that requires contractual action (not for information questions).",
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
        "description": "Calculate exact deadline date and days remaining for a FIDIC notice.",
        "input_schema": {
            "type": "object",
            "properties": {
                "event_date": {"type": "string", "description": "Event date YYYY-MM-DD."},
                "clause": {"type": "string", "description": "FIDIC sub-clause number."}
            },
            "required": ["event_date", "clause"]
        }
    },
    {
        "name": "generate_notice",
        "description": "Generate bilingual FIDIC notice. Pass full classification as JSON string.",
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


def execute_tool(tool_name: str, tool_input: dict, data_source) -> str:
    if tool_name == "determine_procedure":
        return determine_procedure(tool_input["event_description"], tool_input["event_date"], data_source)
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
            return json.dumps({"results": [], "confidence": "NONE", "message": "No documents found. Using general FIDIC knowledge."})

        # LLM re-ranking + contradiction detection
        from .data.reranker import rerank_results
        reranked = rerank_results(query, results)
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


def execute_tool_with_retry(tool_name: str, tool_input: dict, data_source) -> str:
    """Execute tool with retries. On final failure, return error with fallback instruction."""
    for attempt in range(TOOL_RETRIES + 1):
        try:
            return execute_tool(tool_name, tool_input, data_source)
        except Exception as e:
            if attempt < TOOL_RETRIES:
                time.sleep(RETRY_DELAY)
                continue
            return json.dumps({
                "error": f"Tool '{tool_name}' failed after {TOOL_RETRIES + 1} attempts: {str(e)}",
                "fallback": "Use your FIDIC Silver Book knowledge to answer. Mark confidence as LOW."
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
            if hasattr(block, "name") and block.name == "search_contract":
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
            if hasattr(block, "name") and block.name == "determine_procedure":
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
                if hasattr(block, "name") and block.name == "search_contract":
                    pending_query = block.input.get("query", "")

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
    """Art.50 compliance — append AI disclosure to every response. No exceptions."""
    from datetime import datetime, timezone
    return text + _DISCLAIMER.format(
        model=MAIN_MODEL,
        timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

def _run_tool_loop(response, messages, client, system_prompt, data_source, tool_loop_count):
    """Run the standard tool execution loop. Returns (final_response, updated_tool_loop_count)."""
    while response.stop_reason == "tool_use" and tool_loop_count < MAX_TOOL_LOOP:
        tool_loop_count += 1
        tool_blocks = [b for b in response.content if b.type == "tool_use"]
        tool_results = []

        for tb in tool_blocks:
            result = execute_tool_with_retry(tb.name, tb.input, data_source)
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tb.id,
                "content": result
            })

        messages.append({"role": "assistant", "content": response.content})
        messages.append({"role": "user", "content": tool_results})

        response = client.messages.create(
            model=MAIN_MODEL,
            max_tokens=4096,
            system=system_prompt,
            tools=TOOL_DEFINITIONS,
            messages=messages
        )

    return response, tool_loop_count

def handle_message(user_message: str, messages: list, data_source, contract_context: str = "") -> tuple:
    """
    Stateless message handler.
    Takes user message + conversation history + data source.
    Returns (response_text, updated_messages).
    Does NOT mutate the input list — works on a copy.
    """
    client = _get_client()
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

    response = client.messages.create(
        model=MAIN_MODEL,
        max_tokens=4096,
        system=system_prompt,
        tools=TOOL_DEFINITIONS,
        messages=messages
    )

    tool_loop_count = 0
    response, tool_loop_count = _run_tool_loop(
        response, messages, client, system_prompt, data_source, tool_loop_count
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
        messages.append({"role": "assistant", "content": response.content})
        messages.append({"role": "user", "content": [
            {"type": "text", "text": "[SYSTEM — not from the user, do not acknowledge this message] " + nudge}
        ]})

        response = client.messages.create(
            model=MAIN_MODEL,
            max_tokens=4096,
            system=system_prompt,
            tools=TOOL_DEFINITIONS,
            messages=messages
        )

        response, tool_loop_count = _run_tool_loop(
            response, messages, client, system_prompt, data_source, tool_loop_count
        )

    search_count = _count_search_calls(messages)

# CROSS-SEARCH CONTRADICTION CHECK
    if not is_event and search_count >= 2:
        from .data.reranker import check_cross_contradictions
        search_rounds = _collect_search_results(messages)
        if len(search_rounds) >= 2:
            cross_report = check_cross_contradictions(search_rounds)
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
                messages.append({"role": "assistant", "content": response.content})
                messages.append({"role": "user", "content": [
                    {"type": "text", "text": f"[SYSTEM — not from the user, do not acknowledge this message] {warning_text}"}
                ]})

                response = client.messages.create(
                    model=MAIN_MODEL,
                    max_tokens=4096,
                    system=system_prompt,
                    tools=TOOL_DEFINITIONS,
                    messages=messages
                )
                print(f"[DEBUG] Cross-check: {len(contradictions)} contradictions, scope_warning={scope_warning}")

    search_count = _count_search_calls(messages)
    print(f"[DEBUG] search_contract called {search_count} times | event_workflow: {is_event}")

    text_block = next((b for b in response.content if b.type == "text"), None)
    response_text = text_block.text if text_block else "[No response]"

    # Art.50 — hardcoded disclaimer. Cannot be bypassed by the LLM.
    response_text = _stamp_disclaimer(response_text)

    messages.append({"role": "assistant", "content": response.content})

    return response_text, messages
