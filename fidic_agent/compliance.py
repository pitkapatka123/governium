"""
EU AI Act (Regulation 2024/1689) Article 50 — Output Decorator.

Every AI-generated response must carry machine-readable disclosure metadata.
This module wraps agent output at the handler boundary so that:
  1. All API/Lambda responses include ai_disclosure (machine-readable)
  2. An audit record is produced for every generation event
  3. The marker is structural, not cosmetic — it cannot be stripped by UI

Usage:
    from fidic_agent.compliance import decorate_output
    decorated = decorate_output(response_text)
"""

from datetime import datetime, timezone
from .config import MAIN_MODEL

MARKER = "[AI-ASSISTED DOCUMENT]"
STANDARD = "EU-AI-ACT-ART50"
SCHEMA_VERSION = "1.0"


def decorate_output(content: str) -> dict:
    """
    Wrap AI-generated content with Art.50 disclosure metadata.
    Returns a dict with ai_disclosure block + original content.
    """
    return {
        "ai_disclosure": {
            "marker": MARKER,
            "standard": STANDARD,
            "model": MAIN_MODEL,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "version": SCHEMA_VERSION
        },
        "content": content
    }


def build_audit_record(content: str) -> dict:
    """
    Create a standalone audit log entry for persistence.
    Stored per-session so the trail survives conversation resets.
    """
    return {
        "model": MAIN_MODEL,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "standard": STANDARD,
        "content_length": len(content),
        "content_hash": _hash_content(content)
    }


def _hash_content(text: str) -> str:
    """SHA-256 of the response for tamper detection without storing full text twice."""
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
