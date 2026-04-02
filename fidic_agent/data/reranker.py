import json
import anthropic
from ..config import CLASSIFIER_MODEL, get_api_key

_client = None

def _get_client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=get_api_key())
    return _client

RERANK_PROMPT = """You are a search result evaluator for a construction project (FEC Popovich, 100 MWp solar plant, Bulgaria).

Given a user query and a list of document chunks, do two things:

1. Score each chunk's relevance to ANSWERING the query:
   - RELEVANT: directly helps answer the query
   - PARTIAL: related topic but doesn't directly answer
   - IRRELEVANT: does not help answer the query

2. Check if any chunks CONTRADICT each other (different values for the same parameter, conflicting statements about the same topic).

Respond with ONLY a JSON object, no markdown, no code fences:
{
  "scores": [
    {"index": 0, "relevance": "RELEVANT", "reason": "one sentence"}
  ],
  "contradictions": [
    {"chunks": [0, 2], "description": "Chunk 0 says 100 MWp, chunk 2 says 17 MWp for total project capacity"}
  ]
}"""


def rerank_results(query: str, results: list) -> dict:
    """
    Re-rank search results using LLM verification.
    Filters out irrelevant chunks. Flags contradictions.
    On failure, returns original results unmodified.
    """
    if not results:
        return {"results": results, "contradictions": []}

    chunks_text = []
    for i, r in enumerate(results):
        source = r.get("source", "unknown")
        text = r.get("text", "")[:500]
        chunks_text.append(f"[Chunk {i}] Source: {source}\n{text}")

    try:
        client = _get_client()
        response = client.messages.create(
            model=CLASSIFIER_MODEL,
            max_tokens=500,
            system=RERANK_PROMPT,
            messages=[{
                "role": "user",
                "content": f"QUERY: {query}\n\nCHUNKS:\n" + "\n\n".join(chunks_text)
            }]
        )
        raw = response.content[0].text.strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        evaluation = json.loads(raw)

        scores = evaluation.get("scores", [])
        contradictions = evaluation.get("contradictions", [])

        # Keep RELEVANT and PARTIAL, drop IRRELEVANT
        filtered = []
        for score in scores:
            idx = score.get("index", -1)
            relevance = score.get("relevance", "IRRELEVANT")
            if 0 <= idx < len(results) and relevance in ("RELEVANT", "PARTIAL"):
                result = results[idx].copy()
                result["llm_relevance"] = relevance
                result["llm_reason"] = score.get("reason", "")
                filtered.append(result)

        # If everything was filtered out, return originals with warning
        if not filtered:
            for r in results:
                r["llm_relevance"] = "UNVERIFIED"
            return {"results": results, "contradictions": contradictions}

        return {"results": filtered, "contradictions": contradictions}

    except Exception as e:
        # Fail open — return original results if re-ranking fails
        print(f"[Reranker] Failed: {e}")
        for r in results:
            r["llm_relevance"] = "UNVERIFIED"
        return {"results": results, "contradictions": []}

CROSS_CHECK_PROMPT = """You are a contradiction detector for a construction project (FEC Popovich, 100 MWp solar plant, Bulgaria).

You are given search results from MULTIPLE different searches on the same user question.
Your ONLY job: find contradictions ACROSS the searches — cases where two chunks give
conflicting information about the same parameter, fact, or requirement.

Pay special attention to SCOPE conflicts:
- One chunk says a value for UPI XIII (17.082 MWp) while another says a value for full project (100 MWp) WITHOUT specifying scope
- One chunk gives a different deadline, price, or threshold than another for the same obligation

Respond with ONLY a JSON object, no markdown, no code fences:
{
  "contradictions": [
    {"search_a": 1, "search_b": 3, "description": "Search 1 chunk says O&M is 136,656 EUR (UPI XIII scope) but Search 3 chunk says 800,000 EUR (full project). Different scopes — user must specify which."}
  ],
  "scope_warning": true or false (set true if any result mixes UPI-level and project-level data without explicit scope)
}
If no contradictions found: {"contradictions": [], "scope_warning": false}"""


def check_cross_contradictions(search_results_by_round: list) -> dict:
    """
    Check for contradictions across multiple search rounds.
    Input: list of (query, results) tuples from each search call.
    Returns contradiction report. On failure, returns empty.
    """
    if len(search_results_by_round) < 2:
        return {"contradictions": [], "scope_warning": False}

    summary_parts = []
    for i, (query, results) in enumerate(search_results_by_round):
        summary_parts.append(f"--- SEARCH {i+1} (query: {query}) ---")
        for r in results[:3]:  # Top 3 per search to control token count
            source = r.get("source", "unknown")
            text = r.get("text", "")[:400]
            relevance = r.get("llm_relevance", "UNVERIFIED")
            summary_parts.append(f"[{source}] ({relevance}): {text}")

    try:
        client = _get_client()
        response = client.messages.create(
            model=CLASSIFIER_MODEL,
            max_tokens=400,
            system=CROSS_CHECK_PROMPT,
            messages=[{
                "role": "user",
                "content": "\n".join(summary_parts)
            }]
        )
        raw = response.content[0].text.strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        return json.loads(raw)

    except Exception as e:
        print(f"[Reranker] Cross-check failed: {e}")
        return {"contradictions": [], "scope_warning": False}
