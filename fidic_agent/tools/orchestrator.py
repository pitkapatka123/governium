import json
import anthropic
from ..config import CLASSIFIER_MODEL, get_api_key

CLASSIFICATION_PROMPT = """You are a FIDIC event classifier for a solar plant construction project (FEC Popovich, 100 MWp, Bulgaria).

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
that apply to this event. If the contract specifies a different threshold than standard FIDIC
(e.g., 40 days instead of 28), note this in your reasoning.

Respond with ONLY a JSON object:
{"event_types": ["type1"], "reasoning": "one sentence including any contract-specific thresholds found"}
No markdown, no code fences."""

# Module-level client — reuses connection pool
_client = None

def _get_client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=get_api_key())
    return _client


def determine_procedure(event_description: str, event_date: str, data_source) -> str:
    # Step 0: Search contracts for relevant context BEFORE classifying
    contract_context = ""
    try:
        search_results = data_source.search(event_description, top_k=3)
        if search_results:
            excerpts = []
            for r in search_results:
                conf = r.get("confidence", "NONE")
                if conf in ("HIGH", "MEDIUM"):
                    source = r.get("source", "unknown")
                    text = r.get("text", "")[:500]  # cap per excerpt
                    excerpts.append(f"[{source}]: {text}")
            if excerpts:
                contract_context = "\n\n".join(excerpts[:3])
    except Exception:
        contract_context = ""

    # Step 1: Claude classifies with contract context
    classifier_input = event_description
    if contract_context:
        classifier_input = f"""EVENT DESCRIPTION:
{event_description}

RELEVANT CONTRACT EXCERPTS:
{contract_context}"""

    try:
        client = _get_client()
        response = client.messages.create(
            model=CLASSIFIER_MODEL,
            max_tokens=300,
            system=CLASSIFICATION_PROMPT,
            messages=[{"role": "user", "content": classifier_input}]
        )
        raw = response.content[0].text
        raw = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        result = json.loads(raw)
        event_types = result.get("event_types", [])
        reasoning = result.get("reasoning", "")
    except Exception as e:
        return json.dumps({
            "event_type": "classification_failed",
            "triggers": [],
            "message": f"Classification failed: {str(e)}",
            "event_date": event_date
        })

    if not event_types:
        return json.dumps({
            "event_type": "unclassified",
            "triggers": [],
            "reasoning": reasoning,
            "message": "Event does not match any standard FIDIC procedural chain.",
            "event_date": event_date
        })

    # Step 2: Map event types to procedural chains via data source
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
