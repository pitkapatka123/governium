"""
Sprint 2 W1 — design-003 sub-decision E telemetry bootstrap.

Single function `install_telemetry()` that wires the PII span
scrubber as the FIRST registered processor on the TracerProvider
BEFORE any exporter-bearing processor. The order matters: OpenTelemetry
calls processors in registration order, and the scrubber MUST run
before any exporter sees the span.

WHY a single boot function:
  - design-003 sub-decision E "Mitigation: the boot wiring code lives
    in a single function ... that hardcodes the order, with a
    code-comment + a regression test that asserts the order."
  - The regression test in tests/test_pii_scrubbing_span_processor.py
    asserts the scrubber is at processor-list index 0.

Currently NOT wired into the Lambda boot path. M2 (this commit) lands
the function callable; M4 wires it from the Lambda init in agent.py.
"""
from __future__ import annotations

import logging
from typing import Any

from .pii_scrubbing_processor import PiiScrubbingSpanProcessor

logger = logging.getLogger(__name__)


def install_telemetry(
    *,
    exporter_processor: Any | None = None,
    tracer_provider: Any | None = None,
) -> Any:
    """Install the PII span scrubber + (optionally) an exporter.

    Sequence (design-003 §E):
      1. Resolve the TracerProvider — argument-supplied OR the
         default one from `opentelemetry.trace.get_tracer_provider()`.
         If neither yields a provider supporting `add_span_processor`,
         construct a fresh `opentelemetry.sdk.trace.TracerProvider`
         and set it as the global default.
      2. Add `PiiScrubbingSpanProcessor()` — the strict-whitelist
         redactor — FIRST.
      3. If `exporter_processor` is provided, add it SECOND. Order
         matters: registration order = invocation order. Adding the
         exporter before the scrubber would leak unscrubbed content.

    Returns: the TracerProvider with both processors wired.

    The function is idempotent in spirit but the OTel SDK does not
    deduplicate processors — calling install_telemetry twice would
    register the scrubber twice. Boot path callers (M4) must call
    once at Lambda cold-start.
    """
    if tracer_provider is None:
        from opentelemetry import trace as trace_api
        from opentelemetry.sdk.trace import TracerProvider as SdkTracerProvider

        provider = trace_api.get_tracer_provider()
        if not hasattr(provider, "add_span_processor"):
            # The default no-op ProxyTracerProvider does not support
            # add_span_processor. Replace it with an SDK provider so
            # the bootstrap can wire processors.
            provider = SdkTracerProvider()
            trace_api.set_tracer_provider(provider)
    else:
        provider = tracer_provider

    if not hasattr(provider, "add_span_processor"):
        raise RuntimeError(
            "TracerProvider does not support add_span_processor; "
            "telemetry bootstrap requires opentelemetry.sdk.trace."
        )

    # design-003 sub-decision E step 2 — scrubber FIRST.
    scrubber = PiiScrubbingSpanProcessor()
    provider.add_span_processor(scrubber)
    logger.debug("Installed PiiScrubbingSpanProcessor at TracerProvider")

    # design-003 sub-decision E step 3 — exporter SECOND.
    if exporter_processor is not None:
        provider.add_span_processor(exporter_processor)
        logger.debug("Installed exporter span processor after scrubber")

    return provider
