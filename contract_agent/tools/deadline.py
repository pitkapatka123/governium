import json
import logging
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

URGENCY_THRESHOLDS = {"CRITICAL": 3, "HIGH": 7, "MEDIUM": 14}


def calculate_deadline(event_date_str: str, clause: str, data_source) -> str:
    today = datetime.now().date()

    try:
        event_date = datetime.strptime(event_date_str, "%Y-%m-%d").date()
    except ValueError:
        return json.dumps({"error": "Invalid date format.", "received": event_date_str})

    lookup = data_source.get_deadline(clause)

    if lookup is None:
        return json.dumps({
            "clause": clause, "deadline_days": None, "due_date": None,
            "days_remaining": None, "urgency": "UNKNOWN",
            "warning": f"Clause {clause} not found. Manual review required."
        })

    if lookup["days"] is None:
        return json.dumps({
            "clause": clause, "deadline_type": lookup["description"],
            "deadline_type_bg": lookup.get("description_bg", ""),
            "deadline_days": None, "due_date": None, "days_remaining": None,
            "urgency": "MANUAL_REVIEW",
            "warning": f"Clause {clause} has no fixed deadline."
        })

    deadline_days = lookup["days"]
    due_date = event_date + timedelta(days=deadline_days)
    days_remaining = (due_date - today).days

    if days_remaining <= 0:
        urgency = "EXPIRED"
    elif days_remaining <= URGENCY_THRESHOLDS["CRITICAL"]:
        urgency = "CRITICAL"
    elif days_remaining <= URGENCY_THRESHOLDS["HIGH"]:
        urgency = "HIGH"
    elif days_remaining <= URGENCY_THRESHOLDS["MEDIUM"]:
        urgency = "MEDIUM"
    else:
        urgency = "LOW"

    logger.info("Deadline calculated: clause=%s, days=%s, due=%s, remaining=%d, urgency=%s",
                clause, deadline_days, due_date.isoformat(), days_remaining, urgency)

    return json.dumps({
        "clause": clause, "deadline_type": lookup["description"],
        "deadline_type_bg": lookup.get("description_bg", ""),
        "event_date": event_date_str, "deadline_days": deadline_days,
        "due_date": due_date.isoformat(), "days_remaining": days_remaining,
        "urgency": urgency, "today": today.isoformat()
    })
