"""
Sprint 2 W1 — Telemetry subpackage.

Hosts the PII span scrubber + telemetry bootstrap. The bootstrap is
callable via `install_telemetry()` but is NOT YET wired into the
Lambda boot path (per design-006 sub-decision A — M2 commit lands
the wiring; M4 calls it from the Lambda init).

Public surface:
  - PiiScrubbingSpanProcessor — design-003 strict-whitelist redaction
    SpanProcessor.
  - install_telemetry — design-003 sub-decision E registration order
    (scrubber first, then exporter).
"""

from .pii_scrubbing_processor import PiiScrubbingSpanProcessor
from .bootstrap import install_telemetry

__all__ = [
    "PiiScrubbingSpanProcessor",
    "install_telemetry",
]
