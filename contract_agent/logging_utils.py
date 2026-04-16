"""Shared logging utilities with PII-safe filename hashing.

Filenames in this codebase may contain PII (contract-party names, project
codes, author initials, CV-style "FirstName_LastName_*.pdf") and MUST NOT
reach CloudWatch Logs verbatim. This module provides a single
deterministic hash helper so every log site across the package uses the
same surrogate format and operators can correlate events across a single
ingestion by hash.

Design intent:
    - Single source of truth for PII-safe filename surrogate format.
    - Leaf-only dependencies (``hashlib`` stdlib) — no import from any
      other contract_agent module — so this file is safe to import from
      anywhere (``pii.py``, ``pii_llm.py``, ``ingest.py``, ``handler.py``)
      without risking a circular dependency.
    - Deterministic: same filename always produces same hash; operators
      can still correlate log events per-ingestion by matching the hash.

Cycle 2 Stage 3 Sec M01: centralised after the filename-in-log PII sweep
found that the ``_hash_filename`` helper defined in ``pii_llm.py`` was
only used there, while raw filenames still flowed through ``%s``-formatted
log messages in ``ingest.py``, ``pii.py``, and ``handler.py``. Extracting
to this leaf utility lets all four files import a single helper without
creating a circular dependency (``pii_llm`` already imports from ``pii``,
so the helper could not live there either).
"""

import hashlib


def hash_filename(filename: str, prefix_length: int = 16) -> str:
    """Hash a filename to SHA-256 hex for safe CloudWatch logging.

    Filenames may contain PII (e.g., names in CV filenames) and should
    never reach CloudWatch Logs verbatim. Use this helper everywhere a
    filename would otherwise be logged.

    Args:
        filename: The filename to hash. An empty string returns an empty
            string (the caller can still include the field in ``extra``
            without a ``None`` check).
        prefix_length: Number of hex characters to return. Default 16
            (64 bits of collision resistance — ample for per-ingestion
            correlation; not intended as a cryptographic primitive).

    Returns:
        The first ``prefix_length`` hex characters of
        ``SHA-256(filename.encode("utf-8"))``. Empty string if the input
        is empty.
    """
    if not filename:
        return ""
    return hashlib.sha256(filename.encode("utf-8")).hexdigest()[:prefix_length]
