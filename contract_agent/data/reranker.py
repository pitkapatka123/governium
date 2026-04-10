import re
import json
import logging

from .. import llm_client

logger = logging.getLogger(__name__)


# ---- Input sanitization (C-06: prompt injection prevention) ----
# Strip characters that could be used to inject instructions into LLM prompts.
_SANITIZE_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')  # control chars
_MAX_QUERY_LEN = 2000


def _sanitize_input(text, max_len: int = _MAX_QUERY_LEN) -> str:
    """Strip control characters and truncate to prevent prompt injection.

    Defensive: coerces non-string input to str. The callers
    (_build_rerank_prompt, check_cross_contradictions) receive query
    values from _collect_search_results which SHOULD be strings, but
    the Bedrock dict response format can produce None or list values
    in edge cases where tool_result content parsing fails silently.
    """
    if not isinstance(text, str):
        text = str(text) if text is not None else ""
    text = _SANITIZE_RE.sub('', text)
    return text[:max_len]


_RERANK_BASE = """You are a search result evaluator for a construction project.{context}

Given a user query and a list of document chunks, do two things:

1. Score each chunk's relevance to ANSWERING the query:
   - RELEVANT: directly helps answer the query
   - PARTIAL: related topic but doesn't directly answer
   - IRRELEVANT: does not help answer the query

2. Check if any chunks CONTRADICT each other (different values for the same parameter, conflicting statements about the same topic).

Respond with ONLY a JSON object, no markdown, no code fences:
{{
  "scores": [
    {{"index": 0, "relevance": "RELEVANT", "reason": "one sentence"}}
  ],
  "contradictions": [
    {{"chunks": [0, 2], "description": "Chunk 0 says 100 MWp, chunk 2 says 17 MWp for total project capacity"}}
  ]
}}"""


def _build_rerank_prompt(project_context: str = "") -> str:
    ctx = f"\nProject context: {project_context}" if project_context else ""
    return _RERANK_BASE.format(context=ctx)


def rerank_results(query: str, results: list, project_context: str = "") -> dict:
    """
    Re-rank search results using LLM verification.
    Filters out irrelevant chunks. Flags contradictions.
    On failure, returns COPIES of original results (never mutates caller's data).
    """
    if not results:
        return {"results": [], "contradictions": []}

    # Sanitize query to prevent prompt injection (C-06)
    safe_query = _sanitize_input(query)

    chunks_text = []
    for i, r in enumerate(results):
        source = r.get("source", "unknown")
        text = r.get("text", "")[:500]
        chunks_text.append(f"[Chunk {i}] Source: {source}\n{text}")

    try:
        response = llm_client.invoke(
            model=llm_client.resolve_classifier_model(),
            max_tokens=500,
            timeout=30.0,
            system=_build_rerank_prompt(project_context),
            messages=[{
                "role": "user",
                "content": f"QUERY: {safe_query}\n\nCHUNKS:\n" + "\n\n".join(chunks_text)
            }],
        )
        raw = response["content"][0]["text"].strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        evaluation = json.loads(raw)

        scores = evaluation.get("scores", [])
        contradictions = evaluation.get("contradictions", [])

        # Keep RELEVANT and PARTIAL, drop IRRELEVANT (always copy, never mutate)
        filtered = []
        for score in scores:
            idx = score.get("index", -1)
            relevance = score.get("relevance", "IRRELEVANT")
            if 0 <= idx < len(results) and relevance in ("RELEVANT", "PARTIAL"):
                result = results[idx].copy()
                result["llm_relevance"] = relevance
                result["llm_reason"] = score.get("reason", "")
                filtered.append(result)

        # If everything was filtered out, return copies with UNVERIFIED (C-05: never mutate originals)
        if not filtered:
            fallback = [r.copy() for r in results]
            for r in fallback:
                r["llm_relevance"] = "UNVERIFIED"
            return {"results": fallback, "contradictions": contradictions}

        return {"results": filtered, "contradictions": contradictions}

    except Exception as e:
        # Fail open — return copies of original results if re-ranking fails
        logger.warning("Reranker failed: %s", e)
        fallback = [r.copy() for r in results]
        for r in fallback:
            r["llm_relevance"] = "UNVERIFIED"
        return {"results": fallback, "contradictions": []}

_CROSS_CHECK_BASE = """You are a contradiction detector for a construction project.{context}

You are given search results from MULTIPLE different searches on the same user question.
Your ONLY job: find contradictions ACROSS the searches — cases where two chunks give
conflicting information about the same parameter, fact, or requirement.

Pay special attention to SCOPE conflicts:
- One chunk says a value for one scope while another says a different value for a broader/narrower scope
- One chunk gives a different deadline, price, or threshold than another for the same obligation

Respond with ONLY a JSON object, no markdown, no code fences:
{{
  "contradictions": [
    {{"search_a": 1, "search_b": 3, "description": "description of contradiction"}}
  ],
  "scope_warning": true or false (set true if any result mixes different scope levels without explicit scope)
}}
If no contradictions found: {{"contradictions": [], "scope_warning": false}}"""


def _build_cross_check_prompt(project_context: str = "") -> str:
    ctx = f"\nProject context: {project_context}" if project_context else ""
    return _CROSS_CHECK_BASE.format(context=ctx)


def check_cross_contradictions(search_results_by_round: list,
                               project_context: str = "") -> dict:
    """
    Check for contradictions across multiple search rounds.
    Input: list of (query, results) tuples from each search call.
    Returns contradiction report. On failure, returns empty.
    """
    if len(search_results_by_round) < 2:
        return {"contradictions": [], "scope_warning": False}

    summary_parts = []
    for i, (query, results) in enumerate(search_results_by_round):
        safe_query = _sanitize_input(query, max_len=500)
        summary_parts.append(f"--- SEARCH {i+1} (query: {safe_query}) ---")
        for r in results[:3]:  # Top 3 per search to control token count
            source = r.get("source", "unknown")
            text = r.get("text", "")[:400]
            relevance = r.get("llm_relevance", "UNVERIFIED")
            summary_parts.append(f"[{source}] ({relevance}): {text}")

    try:
        response = llm_client.invoke(
            model=llm_client.resolve_classifier_model(),
            max_tokens=400,
            timeout=30.0,
            system=_build_cross_check_prompt(project_context),
            messages=[{
                "role": "user",
                "content": "\n".join(summary_parts)
            }],
        )
        raw = response["content"][0]["text"].strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        return json.loads(raw)

    except Exception as e:
        logger.warning("Cross-check failed: %s", e)
        return {"contradictions": [], "scope_warning": False}
