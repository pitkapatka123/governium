"""
Event classifier for construction-contract events.

The orchestrator takes an event description + date from the user,
searches the ingested contract for relevant excerpts, asks the classifier
(Sonnet) to categorize the event into one or more high-level types, and
returns a structured handoff telling the main agent what to search for
next via ``search_contract``.

WHY NO MORE CHAIN MAPPING:
    An earlier version of this module called ``data_source.get_chain()``
    to look up procedural chains (trigger clauses, deadlines) for each
    classified event type. Those chains used to come from a hardcoded
    deadlines/chains table that reproduced proprietary contract-standard
    clause data verbatim — a copyright exposure. That file has been
    deleted (ADR #6, DEC-019) and ``ContractSource.get_chain()`` now
    returns ``None`` as a fail-closed placeholder.

    Rather than silently returning empty ``matched_events`` / empty
    ``execution_plan`` (which confused the model), the orchestrator now
    explicitly returns a classification-only result with an instruction
    telling the main agent to use ``search_contract`` to find the actual
    procedural chains inside the client's own ingested contract. This is
    the correct architecture per DEC-019: every factual claim must come
    from search results over the client's documents, not from a
    hardcoded lookup table.

    The chain-mapping logic (``_map_events_to_chains``) has been removed
    entirely. Do not resurrect it without re-opening ADR #6.
"""
import json
import logging

from .. import llm_client

logger = logging.getLogger(__name__)

# NOTE: The literal JSON example at the bottom of this template uses
# doubled ``{{`` and ``}}`` because _build_classification_prompt() calls
# .format(context=...) on it. Without the doubling, str.format tries to
# interpret ``{"event_types"}`` as a format placeholder and crashes with
# ``KeyError``. This was a pre-existing production bug uncovered by the
# Stage 1 audit — no test had previously exercised the code path.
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
{{"event_types": ["type1"], "reasoning": "one sentence including any contract-specific thresholds found"}}
No markdown, no code fences."""

# Instruction text embedded in the classifier handoff. Kept as a constant so
# tests can assert exact wording and so the agent prompt can be cross-
# referenced.
_HANDOFF_INSTRUCTION = (
    "The event has been classified. To find the actual procedural chains "
    "(notice clauses, deadlines, required actions) that apply, call "
    "search_contract with queries derived from the event_types and any "
    "clause references in the reasoning above. Rely on the ingested "
    "contract — do not use trained knowledge of any contract standard."
)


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
    """Call the classifier model to classify an event.
    Returns (event_types, reasoning). Raises on API or parsing failure.

    Uses the provider-agnostic llm_client.invoke() wrapper so the
    classifier path flips automatically between Bedrock and Anthropic
    based on LLM_PROVIDER (ADR #15).
    """
    response = llm_client.invoke(
        model=llm_client.resolve_classifier_model(),
        max_tokens=300,
        system=_build_classification_prompt(project_context),
        messages=[{"role": "user", "content": classifier_input}],
    )
    raw = response["content"][0]["text"]
    raw = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    result = json.loads(raw)
    return result.get("event_types", []), result.get("reasoning", "")


def determine_procedure(event_description: str, event_date: str, data_source,
                        project_context: str = "") -> str:
    """
    Classify an event and hand off to the main agent for contract-grounded
    procedural-chain lookup via search_contract.

    Return shape (JSON-serialized):
        {
            "status": "classified" | "unclassified" | "classification_failed",
            "event_types": [...],           # may be empty
            "reasoning": "...",             # classifier rationale, may be empty
            "contract_context_used": bool,
            "event_date": "YYYY-MM-DD",
            "instruction": "..."            # tells the agent what to do next
        }

    There is no execution_plan, no matched_events, no trigger_clauses —
    those used to come from a hardcoded contract-standard chain table
    (deleted per ADR #6 / DEC-019) and must now be derived from the
    client's ingested contract via search_contract on the caller side.
    """
    # Step 0: Search contracts for relevant context BEFORE classifying
    contract_context = _search_contract_context(event_description, data_source)

    logger.info("Classifying event: %d chars | date: %s | search_results: %d excerpts",
                len(event_description) if event_description else 0, event_date,
                len(contract_context.split("\n\n")) if contract_context else 0)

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
            "status": "classification_failed",
            "event_types": [],
            "reasoning": "",
            "contract_context_used": bool(contract_context),
            "event_date": event_date,
            "instruction": (
                "Classification failed. Call search_contract directly with "
                "the user's original event description to find relevant "
                "contract clauses."
            ),
        }, ensure_ascii=False)

    logger.info("Classification result: event_types=%s, reasoning=%d chars", event_types, len(reasoning) if reasoning else 0)

    if not event_types:
        return json.dumps({
            "status": "unclassified",
            "event_types": [],
            "reasoning": reasoning,
            "contract_context_used": bool(contract_context),
            "event_date": event_date,
            "instruction": (
                "The classifier could not match the event to a known type. "
                "Call search_contract with the user's original event "
                "description and any keywords from the reasoning to find "
                "whatever the ingested contract says about this situation."
            ),
        }, ensure_ascii=False)

    return json.dumps({
        "status": "classified",
        "event_types": event_types,
        "reasoning": reasoning,
        "contract_context_used": bool(contract_context),
        "event_date": event_date,
        "instruction": _HANDOFF_INSTRUCTION,
    }, ensure_ascii=False)
