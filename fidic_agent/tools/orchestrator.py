import json
import logging
from ..config import CLASSIFIER_MODEL, get_anthropic_client

logger = logging.getLogger(__name__)

_CLASSIFICATION_BASE = """You are a contract event classifier for a construction project.{context}

Given an event description AND relevant contract excerpts found in the project documents, classify the event into one or more event types.

Available event types:
- exceptional_event: natural disasters, floods, earthquakes, storms, force majeure, pandemics
- eot_rejected: Employer's Representative rejected an Extension of Time claim
- variation_order: Employer's Representative issued a variation/change order
- defect_notice: defects found in construction, poor quality, non-compliant installation
- payment_overdue: payment not received, invoice overdue
- safety_incident: worker injury, death, accident, fire, collapse
- suspension_by_employer: Employer ordered work to stop

IMPORTANT: Use the contract excerpts to identify specific thresholds, deadlines, and conditions
that apply to this event. The excerpts come from the client's actual ingested contract — rely
on them, not on generic knowledge of construction contract standards. If an excerpt specifies
a threshold (e.g., 40 days instead of 28), note it in your reasoning and cite the excerpt.

Respond with ONLY a JSON object:
{"event_types": ["type1"], "reasoning": "one sentence including any contract-specific thresholds found"}
No markdown, no code fences."""

def _get_client():
    """Return shared Anthropic client from config module."""
    return get_anthropic_client()


def _build_classification_prompt(project_context: str = "") -> str:
    ctx = f"\nProject context: {project_context}" if project_context else ""
    return _CLASSIFICATION_BASE.format(context=ctx)


def _search_contract_context(event_description, data_source):
    """Search contracts for relevant context excerpts (HIGH/MEDIUM confidence)."""
    try:
        search_results = data_source.search(event_description, top_k=3)
        if not search_results:
            return ""
        excerpts = []
        for r in search_results:
            conf = r.get("confidence", "NONE")
            if conf in ("HIGH", "MEDIUM"):
                source = r.get("source", "unknown")
                text = r.get("text", "")[:500]
                excerpts.append(f"[{source}]: {text}")
        return "\n\n".join(excerpts[:3]) if excerpts else ""
    except Exception as e:
        logger.warning("Contract search failed during event classification: %s", e)
        return ""


def _classify_event(classifier_input, project_context):
    """Call Claude to classify an event. Returns (event_types, reasoning).
    Raises on API or parsing failure."""
    client = _get_client()
    response = client.messages.create(
        model=CLASSIFIER_MODEL,
        max_tokens=300,
        system=_build_classification_prompt(project_context),
        messages=[{"role": "user", "content": classifier_input}]
    )
    raw = response.content[0].text
    raw = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    result = json.loads(raw)
    return result.get("event_types", []), result.get("reasoning", "")


def _map_events_to_chains(event_types, data_source):
    """Map event types to procedural chains.
    Returns (matched_events, trigger_clauses, assess_clauses)."""
    matched_events = []
    for event_type in event_types:
        chain = data_source.get_chain(event_type)
        if chain:
            matched_events.append({
                "event_type": event_type,
                "triggers": chain["triggers"],
                "order": chain["order"],
                "description": chain["description"],
                "description_bg": chain["description_bg"],
                "assess_also": chain.get("assess_also", []),
                "assess_condition": chain.get("assess_condition", "")
            })

    all_clauses = []
    for event in matched_events:
        for clause in event["triggers"]:
            if clause not in all_clauses:
                all_clauses.append(clause)

    assess_clauses = []
    for event in matched_events:
        for clause in event.get("assess_also", []):
            if clause not in all_clauses and clause not in assess_clauses:
                assess_clauses.append(clause)

    return matched_events, all_clauses, assess_clauses


def determine_procedure(event_description: str, event_date: str, data_source,
                        project_context: str = "") -> str:
    # Step 0: Search contracts for relevant context BEFORE classifying
    contract_context = _search_contract_context(event_description, data_source)

    logger.info("Classifying event: %.100s | date: %s | search_results: %d excerpts",
                event_description, event_date, len(contract_context.split("\n\n")) if contract_context else 0)

    # Step 1: Build classifier input and classify
    classifier_input = event_description
    if contract_context:
        classifier_input = f"""EVENT DESCRIPTION:
{event_description}

RELEVANT CONTRACT EXCERPTS:
{contract_context}"""

    try:
        event_types, reasoning = _classify_event(classifier_input, project_context)
    except Exception as e:
        logger.error("Event classification failed: %s", e, exc_info=True)
        return json.dumps({
            "event_type": "classification_failed",
            "triggers": [],
            "message": "Classification failed",
            "event_date": event_date
        })

    logger.info("Classification result: event_types=%s, reasoning=%.100s", event_types, reasoning)

    if not event_types:
        return json.dumps({
            "event_type": "unclassified",
            "triggers": [],
            "reasoning": reasoning,
            "message": "Event does not match any procedural chain derived from the ingested contract.",
            "event_date": event_date
        })

    # Step 2: Map event types to procedural chains
    matched_events, all_clauses, assess_clauses = _map_events_to_chains(event_types, data_source)

    return json.dumps({
        "matched_events": matched_events,
        "reasoning": reasoning,
        "contract_context_used": bool(contract_context),
        "execution_plan": {
            "trigger_clauses": all_clauses,
            "assess_clauses": assess_clauses,
            "event_date": event_date,
            "total_notices": len(all_clauses),
            "instruction": f"Calculate deadlines for {all_clauses} using {event_date}, then generate notices."
        }
    }, ensure_ascii=False)
