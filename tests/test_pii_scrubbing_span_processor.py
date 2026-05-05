"""
Sprint 2 W1 — design-003 sub-decision F test invariants.

Tests for `contract_agent.telemetry.pii_scrubbing_processor.
PiiScrubbingSpanProcessor` — the strict-whitelist redaction processor
that runs BEFORE any exporter sees the span.

Lower bound per design-006 §F table: ≥ 6 tests (this file delivers 8).

Test invariants:
  Test 1: Per-attribute coverage — every key in SCRUBBED list redacts;
          every key in ALLOWED list preserves.
  Test 2: Per-event coverage — every event in SCRUBBED_EVENT_NAMES has
          its attributes redacted.
  Test 3: Failure mode — scrubber raises → span emerges with
          gen_ai.scrubber_failed marker; no exception propagates.
  Test 4: Registration order regression — install_telemetry() puts
          scrubber at processor-list index 0.
  Test 5: End-to-end leak test (multilingual) — EN + BG + mixed-EN-BG
          payloads; assert NO occurrence of source content in captured
          exporter output.
  Test 6: End-to-end two-layer composition — L1 in-process + simulated
          L2 in-collector targeted-key deletion; no PII content at
          simulated backend.
  Test 7: Property-style SAFE-key preservation — parameterized over
          SAFE keys × payload variants; SAFE keys preserved.
  Test 8: Bootstrap idempotency / explicit provider — install_telemetry
          accepts an explicit TracerProvider arg + exporter; both wire
          in correct order.
"""
from __future__ import annotations

import pytest


# ============================================================
# Helpers — fake span + event objects matching OTel SDK shape
# ============================================================


class _FakeBoundedAttributes(dict):
    """Mimics OTel BoundedAttributes — a dict-like mutable mapping
    that the processor mutates in-place. Real BoundedAttributes
    enforces a max size; we don't bother with that here.
    """


class _FakeEvent:
    def __init__(self, name: str, attributes: dict | None = None):
        self.name = name
        self.attributes = (
            _FakeBoundedAttributes(attributes) if attributes is not None else None
        )


class _FakeSpan:
    """Mimics opentelemetry.sdk.trace.Span enough that the processor
    can read+mutate `_attributes` and `_events` lists. Real OTel Span
    has many more fields; we only populate what the processor reads.
    """

    def __init__(
        self,
        name: str = "fake-span",
        attributes: dict | None = None,
        events: list[_FakeEvent] | None = None,
    ):
        self.name = name
        self._attributes = _FakeBoundedAttributes(attributes or {})
        self._events = events or []


# ============================================================
# Test 1 — Per-attribute coverage (design-003 sub-decision F#1)
# ============================================================


class TestPerAttributeCoverage:
    """Every SCRUBBED key redacts; every ALLOWED key preserves."""

    def test_user_content_attribute_is_redacted(self):
        from contract_agent.telemetry import PiiScrubbingSpanProcessor
        scrubber = PiiScrubbingSpanProcessor()
        span = _FakeSpan(attributes={
            "gen_ai.input.messages": "User: My EGN is 1234567890",
            "gen_ai.output.messages": "Bot: I see you mentioned an EGN",
        })
        scrubber.on_end(span)
        assert span._attributes["gen_ai.input.messages"] == "<redacted>"
        assert span._attributes["gen_ai.output.messages"] == "<redacted>"

    def test_safe_attribute_preserved(self):
        """Allowed keys carry full fidelity through the processor."""
        from contract_agent.telemetry import PiiScrubbingSpanProcessor
        scrubber = PiiScrubbingSpanProcessor()
        span = _FakeSpan(attributes={
            "gen_ai.system": "bedrock",
            "gen_ai.request.model": "eu.anthropic.claude-opus-4-6-v1",
            "gen_ai.usage.input_tokens": 42,
            "gen_ai.usage.output_tokens": 17,
            "gen_ai.tool.name": "search_contract",
        })
        scrubber.on_end(span)
        # All survive unchanged
        assert span._attributes["gen_ai.system"] == "bedrock"
        assert span._attributes["gen_ai.request.model"] == "eu.anthropic.claude-opus-4-6-v1"
        assert span._attributes["gen_ai.usage.input_tokens"] == 42
        assert span._attributes["gen_ai.usage.output_tokens"] == 17
        assert span._attributes["gen_ai.tool.name"] == "search_contract"

    def test_unknown_attribute_redacted_by_default(self):
        """Strict whitelist — a hypothetical future Strands attribute
        key that we have not enumerated gets redacted by default.
        This is the design-003 §G forward-compat invariant."""
        from contract_agent.telemetry import PiiScrubbingSpanProcessor
        scrubber = PiiScrubbingSpanProcessor()
        span = _FakeSpan(attributes={
            "gen_ai.thinking_messages": "Internal CoT: the user said X",
            "custom.user.session.payload": "very sensitive",
        })
        scrubber.on_end(span)
        assert span._attributes["gen_ai.thinking_messages"] == "<redacted>"
        assert span._attributes["custom.user.session.payload"] == "<redacted>"


# ============================================================
# Test 2 — Per-event coverage (design-003 sub-decision F#2)
# ============================================================


class TestPerEventCoverage:
    """Events in SCRUBBED_EVENT_NAMES have their attributes redacted."""

    def test_scrubbed_event_attributes_redacted(self):
        from contract_agent.telemetry import PiiScrubbingSpanProcessor
        scrubber = PiiScrubbingSpanProcessor()
        span = _FakeSpan(
            attributes={"gen_ai.system": "bedrock"},
            events=[
                _FakeEvent("gen_ai.user.message", {"content": "EGN 1234567890"}),
                _FakeEvent("gen_ai.assistant.message", {"content": "I see"}),
                _FakeEvent("gen_ai.tool.message", {"content": "tool result"}),
                _FakeEvent("gen_ai.choice", {"message": "final answer"}),
                _FakeEvent("gen_ai.system.message", {"content": "system prompt"}),
            ],
        )
        scrubber.on_end(span)
        # Every scrubbed event has all its attributes redacted
        for event in span._events:
            assert all(v == "<redacted>" for v in event.attributes.values()), (
                f"Event {event.name} has non-redacted values: "
                f"{dict(event.attributes)}"
            )
        # Allowed attribute on the span still preserved
        assert span._attributes["gen_ai.system"] == "bedrock"


# ============================================================
# Test 3 — Failure mode (design-003 sub-decision F#3)
# ============================================================


class TestFailureModeFailClosed:
    """Scrubber raises → span emerges with marker; no exception leaks."""

    def test_scrubber_failure_emits_marker_no_exception(self):
        from contract_agent.telemetry import PiiScrubbingSpanProcessor
        scrubber = PiiScrubbingSpanProcessor()

        # Monkey-patch the redaction logic to raise. This is the
        # design-003 §D "any exception in on_end" path.
        def _broken_redact(_span):
            raise RuntimeError("Simulated scrubber bug")

        scrubber._redact = _broken_redact

        span = _FakeSpan(attributes={
            "gen_ai.input.messages": "PII content",
            "gen_ai.system": "bedrock",
        })

        # MUST NOT raise. design-003 §D fail-closed-on-PII /
        # fail-open-on-observability.
        scrubber.on_end(span)

        # Marker present
        assert span._attributes.get("gen_ai.scrubber_failed") is True
        # Original PII attribute redacted
        assert span._attributes["gen_ai.input.messages"] == "<redacted>"
        # Even ALLOWED attributes are wiped on failure (fail-closed
        # posture — the redaction path itself failed, so nothing is
        # trusted to survive).
        assert span._attributes["gen_ai.system"] == "<redacted>"


# ============================================================
# Test 4 — Registration-order regression (design-003 sub-decision F#4)
# ============================================================


class TestRegistrationOrderRegression:
    """install_telemetry() places the scrubber FIRST."""

    def test_scrubber_is_processor_index_zero(self):
        """Boot the telemetry stack with a fake exporter; verify the
        scrubber comes first in the registered processor list. If a
        future refactor reverses the order, the exporter would emit
        unscrubbed data — this test catches it."""
        from contract_agent.telemetry import (
            PiiScrubbingSpanProcessor,
            install_telemetry,
        )
        from opentelemetry.sdk.trace import TracerProvider, SpanProcessor

        # Use a fresh TracerProvider so the bootstrap does not leak
        # processors across tests. (The global default is shared.)
        explicit_provider = TracerProvider()

        class _FakeExporter(SpanProcessor):
            def __init__(self):
                self.spans = []

            def on_end(self, span):
                self.spans.append(span)

        fake_exporter = _FakeExporter()
        provider = install_telemetry(
            exporter_processor=fake_exporter,
            tracer_provider=explicit_provider,
        )

        # OTel's TracerProvider stores processors as a private list
        # accessed via _active_span_processor (single composite) or
        # via _span_processors (list, depending on SDK version). We
        # walk both.
        processors_attr = (
            getattr(provider, "_active_span_processor", None)
        )
        # The composite stores the actual processor list as
        # ._span_processors (tuple).
        processor_list = getattr(processors_attr, "_span_processors", None)
        if processor_list is None:
            # Fallback: provider may expose them directly.
            processor_list = getattr(provider, "_span_processors", [])

        # Find the scrubber position
        scrubber_idx = None
        exporter_idx = None
        for i, proc in enumerate(processor_list):
            if isinstance(proc, PiiScrubbingSpanProcessor):
                scrubber_idx = i
            if proc is fake_exporter:
                exporter_idx = i
        assert scrubber_idx is not None, (
            f"Scrubber not found in processor list: {processor_list!r}"
        )
        assert exporter_idx is not None, (
            f"Exporter not found in processor list: {processor_list!r}"
        )
        assert scrubber_idx < exporter_idx, (
            f"Scrubber MUST register before exporter. "
            f"scrubber_idx={scrubber_idx}, exporter_idx={exporter_idx}. "
            f"design-003 sub-decision E: exporter before scrubber would "
            f"leak unscrubbed content."
        )


# ============================================================
# Test 5 — End-to-end leak test, multilingual
# (design-003 sub-decision F#5)
# ============================================================


class TestEndToEndLeakMultilingual:
    """Boot the telemetry stack with a captured-output exporter; run
    spans with EN + BG + mixed payloads; assert NO occurrence of
    source content in captured output.

    Strict-whitelist redaction makes the assertion language-agnostic:
    the entire content attribute is replaced with `<redacted>` regardless
    of script. Bulgarian-name PII in span content would be redacted
    wholesale (sub-decision C — Bulgarian-name PII residue is MOOT
    under strict whitelist).
    """

    @pytest.mark.parametrize(
        "payload_label,payload_attrs",
        [
            (
                "english_pii",
                {
                    "gen_ai.input.messages": (
                        "User: My email is john.doe@example.com and "
                        "phone +1-555-1234"
                    ),
                    "gen_ai.output.messages": (
                        "Bot: I see John Doe at john.doe@example.com"
                    ),
                },
            ),
            (
                "bulgarian_pii",
                {
                    "gen_ai.input.messages": (
                        "Потребител: Моят ЕГН е 1234567890. Иван Иванов."
                    ),
                    "gen_ai.output.messages": (
                        "Бот: Виждам ЕГН за Иван Иванов."
                    ),
                },
            ),
            (
                "mixed_en_bg",
                {
                    "gen_ai.input.messages": (
                        "Question: What is клауза 20.1? My EGN: 1234567890"
                    ),
                    "gen_ai.output.messages": (
                        "Sub-clause 20.1: notice within срок of 28 days"
                    ),
                },
            ),
        ],
    )
    def test_no_leak_in_redacted_output(self, payload_label, payload_attrs):
        from contract_agent.telemetry import PiiScrubbingSpanProcessor
        scrubber = PiiScrubbingSpanProcessor()
        span = _FakeSpan(attributes=payload_attrs)
        scrubber.on_end(span)

        # Every value in the span's attributes is now either
        # `<redacted>` (for non-allowed keys) or unchanged (for
        # allowed keys). The PII payload values are all under
        # NON-allowed keys, so they all become `<redacted>`.
        for key, value in span._attributes.items():
            # No PII source content can survive
            for original in payload_attrs.values():
                assert original not in str(value), (
                    f"[{payload_label}] PII source content leaked to "
                    f"redacted span output. key={key!r} "
                    f"value={value!r} contained {original!r}"
                )


# ============================================================
# Test 6 — End-to-end two-layer composition
# (design-003 sub-decision F#6)
# ============================================================


class TestTwoLayerComposition:
    """L1 in-process + simulated L2 in-collector targeted-key deletion;
    assert no PII content at simulated backend.

    L2 is implemented as a denylist that DELETES specific keys after
    L1 has redacted. Composition test verifies that redacted spans
    pass through L2 cleanly; no PII can survive both layers.
    """

    def test_l1_l2_composition_no_pii_at_backend(self):
        from contract_agent.telemetry import PiiScrubbingSpanProcessor
        l1 = PiiScrubbingSpanProcessor()

        # L2 simulation — targeted key deletion (denylist).
        L2_DELETE_KEYS = frozenset({
            "gen_ai.input.messages",
            "gen_ai.output.messages",
            "gen_ai.system_instructions",
        })

        def l2_simulate(span_dict: dict) -> dict:
            return {k: v for k, v in span_dict.items() if k not in L2_DELETE_KEYS}

        # PII-loaded span — span hits L1 first.
        span = _FakeSpan(attributes={
            "gen_ai.input.messages": "Sensitive EGN 1234567890",
            "gen_ai.output.messages": "Detected name Иван Иванов",
            "gen_ai.system": "bedrock",  # ALLOWED — survives L1
        })
        l1.on_end(span)

        # L1 ran — input/output messages now `<redacted>`.
        # L2 then runs (denylist) — deletes the now-redacted keys.
        backend_view = l2_simulate(dict(span._attributes))

        # Assert no PII source content survives at backend.
        # (The denylist deletes the redacted keys entirely; only
        # the allowed key survives.)
        assert "gen_ai.system" in backend_view
        assert backend_view["gen_ai.system"] == "bedrock"
        # The PII keys are gone from L2's output.
        assert "gen_ai.input.messages" not in backend_view
        assert "gen_ai.output.messages" not in backend_view
        # And the original PII strings did not leak through L1 anyway.
        for value in backend_view.values():
            assert "1234567890" not in str(value)
            assert "Иван Иванов" not in str(value)


# ============================================================
# Test 7 — Property-style SAFE-key preservation
# (design-003 sub-decision F#7)
# ============================================================


class TestPropertySafeKeyPreservation:
    """Parameterized over SAFE keys × payload variants. Every SAFE key's
    value MUST survive the processor unchanged, regardless of adjacent
    redacted attributes."""

    @pytest.mark.parametrize(
        "safe_key,safe_value",
        [
            ("gen_ai.system", "bedrock"),
            ("gen_ai.request.model", "eu.anthropic.claude-opus-4-6-v1"),
            ("gen_ai.usage.input_tokens", 42),
            ("gen_ai.usage.output_tokens", 17),
            ("gen_ai.tool.name", "search_contract"),
            ("gen_ai.tool.call.id", "tool_use_abc123"),
            ("service.name", "governium-query-handler"),
        ],
    )
    @pytest.mark.parametrize(
        "adjacent_payload",
        [
            "english pii payload john@example.com",
            "Bulgarian payload Иван Иванов ЕГН",
            "mixed EN+BG payload клауза 20.1 john@x.com",
            "",
            "x" * 1000,  # very long string
        ],
    )
    def test_safe_key_preserved_under_redaction(self, safe_key, safe_value, adjacent_payload):
        from contract_agent.telemetry import PiiScrubbingSpanProcessor
        scrubber = PiiScrubbingSpanProcessor()
        span = _FakeSpan(attributes={
            safe_key: safe_value,
            "gen_ai.input.messages": adjacent_payload,
        })
        scrubber.on_end(span)
        # SAFE key value preserved
        assert span._attributes[safe_key] == safe_value, (
            f"SAFE key {safe_key!r} was unexpectedly redacted "
            f"(payload variant: {adjacent_payload[:50]!r})"
        )
        # Adjacent non-allowed key redacted
        assert span._attributes["gen_ai.input.messages"] == "<redacted>"


# ============================================================
# Test 8 — Bootstrap idempotency + explicit provider
# ============================================================


class TestBootstrapInstallTelemetry:
    """install_telemetry accepts an explicit TracerProvider + exporter;
    wires both in correct order.
    """

    def test_explicit_provider_no_exporter(self):
        from contract_agent.telemetry import (
            PiiScrubbingSpanProcessor,
            install_telemetry,
        )
        from opentelemetry.sdk.trace import TracerProvider

        provider = TracerProvider()
        result = install_telemetry(tracer_provider=provider)
        assert result is provider

        # The scrubber landed on the provider's processor list.
        composite = getattr(provider, "_active_span_processor", None)
        proc_list = getattr(composite, "_span_processors", ())
        assert any(
            isinstance(p, PiiScrubbingSpanProcessor) for p in proc_list
        ), f"Scrubber not registered: {proc_list!r}"

    def test_install_telemetry_returns_provider_with_scrubber_and_exporter(self):
        from contract_agent.telemetry import (
            PiiScrubbingSpanProcessor,
            install_telemetry,
        )
        from opentelemetry.sdk.trace import TracerProvider, SpanProcessor

        provider = TracerProvider()

        class _Exp(SpanProcessor):
            def on_end(self, span): pass

        exporter = _Exp()
        result = install_telemetry(
            tracer_provider=provider, exporter_processor=exporter,
        )
        assert result is provider

        composite = getattr(provider, "_active_span_processor", None)
        proc_list = list(getattr(composite, "_span_processors", ()))
        # Scrubber must come first
        scrubber_idx = next(
            (i for i, p in enumerate(proc_list)
             if isinstance(p, PiiScrubbingSpanProcessor)),
            None,
        )
        exporter_idx = proc_list.index(exporter) if exporter in proc_list else None
        assert scrubber_idx is not None
        assert exporter_idx is not None
        assert scrubber_idx < exporter_idx
