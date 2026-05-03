# Design-003 — `PiiScrubbingSpanProcessor` for OpenTelemetry traces

**Status:** DRAFT
**Authors:** backend-engineer (drafted 2026-05-03, S19)
**Sprint:** Sprint 2 W1
**Lens calibration:** **3-lens** (correctness + security + test-quality). Security sub-carve-out (`.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" sub-carve-out item e — PII detection / scrubbing pipeline shape). This design specifies a new PII-handling primitive that sits on the egress path between Strands' OTel instrumentation and any external observability backend; a flaw here is a GDPR Art.5 / Art.32 incident with regulator notification consequences.

---

## Context

The Strands de-risking spike (`claude_architect_lab/docs/spikes/strands-derisking-2026-04-29.md` §4.3) verified that the `BedrockModel`-based `Agent` invocation generates OpenTelemetry spans whose attributes and events serialize:

- The **full message history** (`gen_ai.user.message`, `gen_ai.assistant.message`, `gen_ai.tool.message` events with `event_attributes={"content": serialize(message["content"])}`).
- The **full system prompt** (`gen_ai.system.message` event with full content).
- **Tool inputs** (`gen_ai.tool.name`, `gen_ai.tool.call.id`, and under the `gen_ai_latest_experimental` semconv opt-in, `gen_ai.input.messages` containing full tool input arguments).
- **Tool outputs** / model output (`gen_ai.choice` event with full message content, including reranker results and tool-call results).
- Token-usage counts (non-PII; safe).

In Governium terms, this means that if any OTLP exporter is registered (or X-Ray is wired via the AWS Distro for OpenTelemetry layer per S18 WU-17 decision B), the following data egresses span the wire to whatever backend the exporter targets:

- Every uploaded contract paragraph passed in user messages
- Every reranked chunk in `search_contract` tool outputs
- Every Opus document-intelligence result from DEC-060 ingestion paths if those paths emit spans
- Every PII-mapped placeholder roundtrip (with the placeholders themselves still acting as pseudonyms but the AROUND-THEM contract context still leaking)
- The full system prompt with any injected tenant context
- The bilingual case-law classifier's input (the user query, potentially containing PII per DEC-059's Bulgarian-name surface)

This is a **GDPR Art.5 (data minimization) and Art.32 (security of processing) incident on day one** if shipped without scrubbing. ADR-001's caveat 2 mandates: a `PiiScrubbingSpanProcessor` MUST be installed BEFORE any OTLP / X-Ray exporter is registered.

The default-off telemetry posture (spike §3) means this is dormant by default — but S18 WU-17 decision B explicitly commits to wiring X-Ray Phase 1 in W1. The scrubber MUST land in the same commit (or in an earlier commit) as the first exporter wiring. Operator-judged ordering: the scrubber's implementation commit lands first; the first exporter-wiring commit references the scrubber by import.

This design specifies the processor's shape, its integration with the existing PII pipeline (`contract_agent/data/pii.py` + `contract_agent/data/pii_llm.py`), the attribute/event keys it must scrub, the failure mode when scrubbing itself errors, and the test invariants that lock it.

## Decision

### Sub-decision A — Architectural shape

The scrubber is an OpenTelemetry `SpanProcessor` subclass installed BEFORE any `BatchSpanProcessor` or `SimpleSpanProcessor` that owns an exporter. OpenTelemetry composes processors in registration order: a span passes through every registered processor in sequence before being dispatched to its exporter. Inserting our processor first gives us the chance to mutate span attributes and events before any exporter sees the unmutated content.

Module location: `contract_agent/telemetry/pii_scrubbing_processor.py` (NEW). The `contract_agent/telemetry/` subpackage is also new — design-006 specifies whether other telemetry-related code (X-Ray exporter wiring, OTLP bootstrap) co-locates under this package.

### Sub-decision B — Span-attribute scrubbing scope

The processor mutates attributes and event payloads on every span before dispatch. The scope of attributes that get scrubbed:

**Attributes that ALWAYS pass through unchanged (safe / required for observability):**
- `gen_ai.system` — provider name (e.g., `"bedrock"`)
- `gen_ai.request.model` — model ID
- `gen_ai.response.model` — model ID
- `gen_ai.usage.input_tokens` / `gen_ai.usage.output_tokens` / `gen_ai.usage.total_tokens`
- `gen_ai.tool.name` (deterministic Python function name; never user-content-derived) — see Open Question 1
- `gen_ai.tool.call.id` (random UUID; never PII)
- HTTP / status / latency attributes
- Service name, resource attributes, span name, span kind

**Attributes that MUST be scrubbed:**
- `gen_ai.input.messages` — full serialized message content (per spike §4.3, under `gen_ai_latest_experimental` semconv)
- `gen_ai.output.messages` — full serialized model output
- `gen_ai.system_instructions` — serialized system prompt parts
- Any attribute whose key starts with `gen_ai.` AND contains `messages`, `content`, `instructions`, `prompt`, or `output`
- Any attribute whose value type is `str` AND length exceeds a configured threshold (default: 256 chars — heuristic for "this is content, not metadata")

**Events that MUST be scrubbed:**
- `gen_ai.user.message` — `event_attributes["content"]` field
- `gen_ai.assistant.message` — `event_attributes["content"]` field
- `gen_ai.system.message` — `event_attributes["content"]` field
- `gen_ai.tool.message` — `event_attributes["content"]` field
- `gen_ai.choice` — `event_attributes["message"]` field

The scrubbing scope list is maintained in a module-level frozen set:

```
SCRUBBED_ATTR_KEYS = frozenset({
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.system_instructions",
    # ... any attribute key per spec list
})

SCRUBBED_EVENT_NAMES = frozenset({
    "gen_ai.user.message",
    "gen_ai.assistant.message",
    "gen_ai.system.message",
    "gen_ai.tool.message",
    "gen_ai.choice",
})
```

Plus the heuristic catch-all (gen_ai.* with content-like key OR long string value) for forward-compat against new Strands semconv versions adding new keys we have not enumerated.

### Sub-decision C — Reuse the existing PII pipeline

The scrubbing implementation reuses `contract_agent/data/pii.py::scrub_pii_from_text()` (or equivalent — the public scrub function exposed by the PII pipeline) for English content. For Bulgarian content, it reuses the Sonnet-based `_extract_bg_names_via_llm()` per DEC-059.

**However:** the span processor runs in a hot path — every `Agent.invoke(...)` produces 1+ spans. Calling Sonnet per-span via `_extract_bg_names_via_llm()` would cost ~$0.001/span and add ~300 ms latency per span. This is incompatible with observability's "low overhead" requirement.

**Resolution:** the scrubber path uses the **regex-only** PII pipeline (the structured-PII detection: emails, phones, EGN, IBAN, names matched by spaCy NER). The Sonnet call is REPLACED in the span-processor path with a faster placeholder strategy:

- For English content: `scrub_pii_from_text(text, lang="en")` — full pipeline (regex + spaCy NER).
- For Bulgarian content (or when language is unknown): regex-only path + `xx_ent_wiki_sm` multilingual fallback per DEC-063's BG dual-path. NO Sonnet call inside the span processor.
- For mixed-language content: regex pass over both EN and BG patterns; spaCy NER pass with whichever spaCy model is most appropriate; document the residue in §Open questions.

This is a calibrated weakening of PII detection inside the span path: the Bulgarian-name detection that DEC-059's Sonnet call provides is sacrificed in exchange for not tripling per-span observability cost. The residual risk is that a Bulgarian person name appearing in a span that the regex+spaCy fallback misses leaks to the observability backend. Mitigations:

1. **Whitelist instead of redact for the most-common-case attributes:** the heuristic catch-all (long string values on `gen_ai.*` keys) is overly broad. A simpler safer rule: any attribute key that is NOT in the explicit SAFE list (sub-decision B's first paragraph) gets fully replaced with the literal string `"<redacted-by-pii-scrubber>"` (no preservation of any structure). Tradeoff: lose attribute content entirely for observability, gain a strict no-leak guarantee.

   **This design picks the strict whitelist option.** The processor REDACTS rather than SCRUBS: any attribute whose key is in `SCRUBBED_ATTR_KEYS`, OR is not in an explicit `ALLOWED_ATTR_KEYS` set (extending the SAFE list), OR is on an event in `SCRUBBED_EVENT_NAMES`, gets its value replaced with `"<redacted>"` literal. The structural attributes (model ID, token counts, latency, span name) continue to flow with full fidelity.

2. The Sonnet-based PII pipeline at DEC-059 still runs in the production path for external-search egress (where it is load-bearing) and for ingestion/contract-parsing paths (DEC-060). Span scrubbing is a separate, more aggressive layer.

This calibration choice is open-question-1-adjacent: the scrubber CAN be elaborated to do regex+spaCy detect-and-replace per-span if observability fidelity becomes a Sprint 2 ship-blocker. The default lock here is "redact, don't try-to-scrub — strict-whitelist." Operator can revisit at the design-doc review.

### Sub-decision D — Failure mode

If the scrubber itself raises (e.g., a malformed span attribute, an unexpected attribute value type), the processor MUST NOT propagate the exception up the OTel pipeline (which would crash the Lambda). The fail-mode is:

1. Catch any exception in the processor's `on_end()` method.
2. Replace ALL attributes and events on the span with a single attribute: `gen_ai.scrubber_failed = True`. Drop all event data.
3. Log a structured warning to CloudWatch via `contract_agent/logging_utils.py`.
4. Allow the span to continue down the processor chain — emptied-out but not crashed.

This is fail-CLOSED-on-PII-leak (the span carries no PII on processor failure) but fail-OPEN-on-observability (the span continues to flow with a failure marker, so the observability backend records that something broke).

### Sub-decision E — Registration order at boot + defense-in-depth layering

The processor MUST be registered BEFORE any exporter-bearing processor. The registration sequence:

1. `tracer_provider = TracerProvider(resource=...)`
2. `tracer_provider.add_span_processor(PiiScrubbingSpanProcessor(...))` — the scrubber.
3. `tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(...)))` OR equivalent X-Ray exporter — the exporter.
4. `trace.set_tracer_provider(tracer_provider)`
5. (then) `Agent(...)` constructions can begin.

If the exporter-bearing processor is added BEFORE the scrubber, the OTel pipeline calls them in registration order — the exporter emits unscrubbed data. This is a DEPLOYMENT ORDER bug, not a code bug. Mitigation: the boot wiring code lives in a single function (e.g., `contract_agent/telemetry/bootstrap.py::install_telemetry()`) that hardcodes the order, with a code-comment + a regression test that asserts the order.

**Defense-in-depth layering (Pass-2 update, post-Pass-1 audit S02 P1):** the in-process span processor described in this design is the **LOAD-BEARING layer** for span PII scrubbing. The infra-engineer's parallel commit `infra-amendment-002-adot-layer.md` adds an in-collector backstop layer that performs targeted-key deletion on the OTLP egress stream from the AWS Distro for OpenTelemetry collector. The two layers compose:

| Layer | Locus | Posture | Purpose |
|---|---|---|---|
| **L1 — `PiiScrubbingSpanProcessor` (this design)** | Lambda process, OTel SDK pipeline | **LOAD-BEARING** strict-whitelist redaction (sub-decision C) | Primary defense. Every span passes through this processor before any exporter sees it. The strict whitelist redacts ALL non-whitelisted attribute / event content, not just detected PII — by design, no leak is possible if this layer fires. |
| **L2 — ADOT collector targeted-key deletion** | OTel collector running as Lambda extension or separate Fargate task | Documentary defense-in-depth, **NOT load-bearing** | Backstop. Targeted-key deletion (specific attribute keys removed before egress to the OTLP backend). Cannot rely on this layer to catch new attribute keys not yet enumerated; serves as audit-trail evidence that two independent layers see the egress stream. |

The L1 (in-process) layer is load-bearing because:
- It runs strictly before any exporter sees the span (OTel SDK guarantee — sub-decision A).
- Its strict-whitelist posture is content-agnostic — any attribute key not in the explicit `ALLOWED_ATTR_KEYS` set is redacted, regardless of what the value contains.
- A bug in L1 fail-mode-routes to "empty span with `gen_ai.scrubber_failed` marker" (sub-decision D) — fail-closed-on-leak.

The L2 (in-collector) layer is documentary defense-in-depth because:
- It runs on the egress stream from the collector to the backend; if the L1 layer has already redacted, L2 sees redacted spans (the operations are idempotent — redacting already-redacted content is a no-op).
- It uses targeted-key deletion (a denylist), which is by definition unable to handle new attribute keys not enumerated in the deletion config. A new Strands version adding `gen_ai.thinking_messages` would silently leak through L2 alone.
- L2's value: a regulator audit can verify TWO independent layers see the egress; the auditor does not have to take the engineering team's word that L1 fired.

**End-to-end test (sub-decision F test #6):** an integration test runs a span through BOTH layers in sequence (L1 in-process + a simulated L2 collector denylist) and asserts no PII content survives at the simulated backend. This locks the layer composition, not just the L1 posture in isolation.

### Sub-decision F — Test invariants

Tests in `tests/test_pii_scrubbing_span_processor.py` (NEW) lock the design:

1. **Per-attribute coverage test:** construct a span with every attribute key in the SCRUBBED list + a sample of safe keys. Run through the processor. Assert every SCRUBBED key has value `"<redacted>"` and every safe key is unchanged.
2. **Per-event coverage test:** construct a span with each `gen_ai.*` event populated with sample contract-paragraph content. Run through the processor. Assert every event's `event_attributes["content"]` (or the equivalent field per OTel API) is `"<redacted>"`.
3. **Failure-mode test:** monkey-patch the redaction logic to raise. Run a span through. Assert the span has `gen_ai.scrubber_failed == True` and no other attributes / events. Assert no exception propagated.
4. **Registration-order regression test:** boot the telemetry stack via `install_telemetry()`. Read back the registered processors on the tracer provider. Assert the scrubber is at index 0 (first to run) and the exporter is at index 1+.
5. **End-to-end leak test (Pass-2 update — multilingual coverage, post-Pass-1 audit T07 P3):** boot the telemetry stack with a captured-output exporter (e.g., `InMemorySpanExporter` for test). Run THREE fake `Agent.invoke(...)` invocations, each producing a span with a known-PII contract paragraph in different languages: (a) English-only payload with EN PII (email, phone, person name); (b) Bulgarian-only payload with BG PII (Bulgarian person name in Cyrillic, EGN ID number, Bulgarian phone format); (c) mixed EN+BG payload (a query in BG plus a tool result in EN). Drain the captured spans. Assert NO occurrence of any of the source contract-paragraph text in the captured output, in any language.
6. **End-to-end two-layer composition test (Pass-2 addition, post-Pass-1 audit S02 P1 — sub-decision E layering invariant; Pass-3 claim-weakening, post-Pass-2 audit F05 P3):** boot the telemetry stack with the in-process L1 processor + a simulated L2 in-collector targeted-key-deletion stage (mock the ADOT collector's deletion behavior in test code). Run a fake `Agent.invoke(...)` producing a span with multilingual PII payload. Pass the resulting redacted span through the simulated L2 stage. Assert the simulated backend captures no PII content in any field. **The test verifies that L2 sees only redacted content from L1 — that is, no PII is present at the L2 boundary** (the practical defense-in-depth claim — both layers see the egress and the composed pipeline produces no leak). The stronger claim "if L1 ever weakens, L2 alone is insufficient and this test fails" is conditional on a parameterized "L1 broken" branch (e.g., a `pytest.parametrize` over `[L1_strict_whitelist, L1_denylist_simulating_weakened]` that runs the same payload through each L1 variant and asserts the L2-only path leaks while the L1-strict path does not). That parameterized variant is **deferred as a Phase-2 hardening test** (`tests/test_pii_scrubbing_layering_lockin.py` or a sibling in the same module) — it requires constructing a deliberately-weakened L1 fixture that flips the SAFE list into a denylist, which is non-trivial test machinery worth its own design conversation. The Phase-1 test #6 above documents the layer-composition contract; the Phase-2 hardening test is what would mechanically lock the contract against silent L1 weakening.
7. **Property-style coverage for SAFE attribute keys (Pass-2 addition, post-Pass-1 audit T03 P2 — Bulgarian-language payload variant):** parameterize a property test over a list of SAFE attribute keys (`gen_ai.system`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`, etc.) AND over a list of input payload variants (English, Bulgarian, mixed, empty, very-long). For each combination assert: SAFE keys' values are PRESERVED unchanged through the processor, even when adjacent attributes are heavily redacted. Catches the failure mode "the redactor accidentally redacts SAFE keys" which would silently kill observability without a per-key explicit whitelist test.

### Sub-decision G — Forward-compat for new Strands semconv versions

If a future Strands version adds new `gen_ai.*` attribute keys carrying PII (e.g., a hypothetical `gen_ai.thinking_messages` for chain-of-thought traces), the strict-whitelist posture in sub-decision C means those new keys get redacted by default until we explicitly add them to `ALLOWED_ATTR_KEYS`. This is the safe direction for forward-compat — new content-like attributes do not silently escape the redaction.

The CVE-monitoring process from design-004 requires reviewing each Strands version bump for new attribute keys. The review checklist includes: (a) does this version add new `gen_ai.*` keys? (b) do they carry user-content-derived data? (c) if so, are they in our SCRUBBED set or are they safely whitelisted?

## Consequences

**Positive:**
- GDPR Art.5 / Art.32 risk on the OTel egress path is closed by design.
- Strict-whitelist posture (redact, don't try-to-scrub) eliminates the residue class where a sophisticated PII pattern slips past detection.
- Failure mode is fail-closed on PII leakage — even a buggy scrubber emits empty spans, never raw content.
- Forward-compat for new Strands SDK versions: new attribute keys are redacted by default until reviewed.

**Negative:**
- **Observability fidelity drops significantly.** Strands' value as an instrumented framework is partially undermined: the span attributes that would carry the most diagnostic value (the actual prompt, the actual response, the actual tool calls) are redacted. What survives: model ID, token counts, latency, tool name, error status. This is enough to debug "the agent took N ms and called M tools" but not enough to debug "what did the model say in this turn."
- **Mitigation for observability fidelity:** when an operator needs to debug a specific incident, they can read the audit-record DynamoDB row directly (DEC-034 / DEC-039 records the model_id + content_hmac + Art.50 disclosure stamp) and the CloudWatch logs (which the structured-logging path emits with whatever sanitization that path has). The OTel surface is for aggregate observability (P50/P99 latency, error rate, token throughput per tenant), not per-request forensics.
- **Bulgarian-name PII residue in the observability path is sacrificed.** Sub-decision C explicitly does not run Sonnet inside the span processor. A Bulgarian person name appearing in span content would be redacted by the strict whitelist (because the entire content attribute is redacted, not the names within it), so this concern is actually MOOT under the strict whitelist. Re-flagged for clarity.
- **Hot-path performance.** The strict-whitelist redaction is O(span size) — iterate attributes, replace with literal. Per-span overhead is ~50µs (rough estimate; verify via design-006 benchmark). Negligible compared to LLM-call latency.
- **Maintenance: the SAFE list of allowed attribute keys must be reviewed whenever Strands or the OTel SDK adds new attribute keys. Tracked via design-004's version-bump review checklist.**

**Invariants preserved:**
- DEC-024 PII adapter pattern — orthogonal; the existing `contract_agent/data/pii.py` pipeline is unchanged. The span processor *uses* parts of it (regex-only path) but does not modify it.
- DEC-059 multilingual PII scrub — preserved unchanged in the production-egress paths (external-search, ingestion). The span processor is a separate, more-aggressive layer (strict whitelist, no Sonnet call) suitable for the observability hot path.
- DEC-060 Opus document intelligence at ingestion — orthogonal.

**Invariants weakened:**
- None. The strict-whitelist posture is a STRENGTHENING relative to "no scrubbing." The observability-fidelity tradeoff is a deliberate operational compromise, not a DEC weakening.

## Alternatives considered

### Detect-and-replace per-span using the full PII pipeline (regex + spaCy NER + Sonnet for BG)

What it is: run the same PII detection pipeline that production-egress paths run. Replace detected PII spans with placeholders. Preserve non-PII content for observability.

Why rejected: per-span Sonnet cost (~$0.001 + ~300 ms) is prohibitive at observability hot-path frequency. spaCy NER alone is ~50–200 ms per span — also too slow when multiplied by every span. Detection-and-replace also has residue: any pattern that detection misses leaks. Strict whitelist eliminates the residue class.

### Disable OTel emission entirely; rely on CloudWatch logs only

What it is: don't wire any exporter. Strands continues to record spans in-memory but they are never exported anywhere. Log structured records via `logging_utils.py` to CloudWatch as today.

Why rejected: S18 WU-17 decision B commits to OTEL+X-Ray Phase 1 in W1. The decision is operator-locked. Observability of LLM-agent behavior is a load-bearing capability for Sprint 2 (P50/P99 latency by tenant, tool-call distribution, retry rate). Closing the door on the exporter loses this.

### Scrubber as a Strands plugin instead of an OTel SpanProcessor

What it is: hook into Strands' plugin API to intercept span creation at the source.

Why rejected: Strands plugins do not expose the span-emit boundary. The OTel `SpanProcessor` ABC is the right hook because it is the standard OTel boundary between span creation and exporter dispatch. Using the OTel mechanism keeps the scrubber portable across Strands versions and other OTel-instrumented libraries we may add later.

### Only enable OTel under a `OBSERVABILITY_ENABLED=true` env-var gate

What it is: gate the entire telemetry bootstrap behind an env var. Default off. Flip on per-environment.

Why considered: this is a DEFENSE-IN-DEPTH addition that is COMPLEMENTARY to the scrubber, not an alternative. Worth adding alongside design-003. Tracked as Open Question 4.

## Open questions

1. **`gen_ai.tool.name` and `gen_ai.tool.call.id` — definitive on safety.** Spike §4.3 left this open: are these fields user-content-derived in Strands v1.37.0? Source inspection at design-006 implementation time should confirm. If `tool.name` is the literal Python function name (e.g., `"search_contract"`) and `tool.call.id` is a random UUID, both are safe to whitelist. If either is constructed from user input, both move to the SCRUBBED set.

2. **Tool inputs / outputs scrubbing scope.** Tool inputs include the `query` string passed to `search_contract` (which is the user's question, often containing PII). Tool outputs include reranked chunk content. The strict-whitelist already redacts these (they appear under `gen_ai.input.messages` / `gen_ai.output.messages` per Strands semconv). Confirm at v1.37.0 implementation that tool inputs/outputs do not appear under any other attribute key not enumerated in this design.

3. **Mixed-language content in spans.** If a span carries content with both English and Bulgarian (a tenant query in Bulgarian + a tool result in English), the strict-whitelist redacts both wholesale. No language detection needed at the span layer.

4. **`OBSERVABILITY_ENABLED` env-var gate.** Should be added alongside this design as an additional safety layer? Default `"false"`; explicit per-environment opt-in. Operator decision at design review.

5. **Test for the literal-string `"<redacted>"` in production logs.** A regression test that scans CloudWatch logs (or the in-memory span output of an integration test) for the literal `"<redacted>"` string should confirm the processor is firing in production. Tracked for design-006 §"Smoke / integration tests."

6. **Sampling vs full-scrub for high-throughput tenants.** Strands supports OTel sampling (e.g., `TraceIdRatioBased(0.1)` for 10% sampling). Sampling reduces per-span cost. But the scrubber's cost is already negligible (sub-decision C "performance" paragraph). Sampling considered orthogonal.

## Test plan

> Per `.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" expectations. Sub-decision F enumerates the test invariants in detail; this section consolidates them into the categories required by orchestration discipline.

### 1. Unit test category

- **`tests/test_pii_scrubbing_span_processor.py`** (NEW, M2 commit) — lower bound ≥ 6 tests per design-006 sub-decision F:
  - **Test 1:** Per-attribute coverage (sub-decision F#1) — every key in `SCRUBBED_ATTR_KEYS` redacts; every key in `ALLOWED_ATTR_KEYS` (the SAFE list) preserves.
  - **Test 2:** Per-event coverage (sub-decision F#2) — every event name in `SCRUBBED_EVENT_NAMES` has its `event_attributes["content"]` (or equivalent) redacted.
  - **Test 3:** Failure-mode (sub-decision F#3) — monkey-patch redaction to raise; span emerges with `gen_ai.scrubber_failed = True`, no exception propagates.
  - **Test 4:** Registration-order regression (sub-decision F#4) — boot via `install_telemetry()`; assert scrubber is at processor-list index 0.
  - **Test 5:** End-to-end leak (sub-decision F#5) — multilingual coverage: EN-only, BG-only, mixed EN+BG payloads; assert NO occurrence of source content in captured exporter output.
  - **Test 6:** End-to-end two-layer composition (sub-decision F#6) — L1 in-process + simulated L2 in-collector deletion; assert no PII content at simulated backend.
  - **Test 7:** Property-style SAFE-key preservation (sub-decision F#7) — parameterized over SAFE keys × payload variants (EN/BG/mixed/empty/very-long); assert SAFE keys preserved.

### 2. Integration test category

- M5 end-to-end (`tests/test_strands_agent_integration.py`, design-006) boots the telemetry stack with the scrubber wired and exercises `handle_message` with a PII-loaded payload, asserting the captured spans contain no PII.
- Smoke test in dev environment (Sprint 2 W2 deliverable): after M2 lands, the operator deploys to dev with the X-Ray exporter wired, invokes the handler with synthetic PII payloads, and inspects the X-Ray Console UI to confirm the spans show `<redacted>` in the relevant attribute fields.

### 3. Regression test (catches drift / future weakening)

- **`SCRUBBED_ATTR_KEYS` + `ALLOWED_ATTR_KEYS` review on every Strands version bump** (per design-004 sub-decision G forward-compat). A new Strands version adding `gen_ai.thinking_messages` (hypothetical) is caught by the strict-whitelist posture (auto-redacts) and flagged in the version-bump review checklist.
- **Strict-whitelist posture lock-in:** if a future refactor accidentally inverts the strict-whitelist into a denylist (would silently leak any new attribute key), `tests/test_pii_scrubbing_span_processor.py::test_property_safe_key_preservation` (test #7) fails because a new attribute key not in `ALLOWED_ATTR_KEYS` would be REDACTED under the whitelist (test passes) but PRESERVED under a denylist (test fails on the leak).
- **Layer-composition lock-in (test #6, with the Pass-3 claim weakening):** test #6 verifies the L1+L2 composition produces no leak at the simulated backend. The MECHANICAL lock against L1 weakening (parameterized "broken L1" branch) is a Phase-2 hardening test deferred per the Pass-3 weakening note in sub-decision F#6.

### 4. Negative test (failure mode)

- Test #3 (failure-mode) is the explicit negative test — scrubber raises, span emerges empty with marker, no leak.
- Cross-language failure surface: a Bulgarian-language payload that misses regex+spaCy detection is REDACTED wholesale by the strict whitelist (test #5b BG-only); the test asserts this.
- Configuration error: an `install_telemetry()` call that registers the exporter BEFORE the scrubber is caught by test #4 (registration-order regression).

### 5. Phase-boundary game-day assertion

- Sprint 2 close: the X-Ray exporter (per S18 WU-17 decision B) is wired in dev with the scrubber in front. Operator-driven inspection of the X-Ray Console confirms span content shows `<redacted>` in the expected fields and shows full fidelity in the SAFE fields (model ID, token counts, latency, span name).
- A regulator-facing review (operator-judged) confirms that no PII content appears in the live observability backend during a sample period. Locks the GDPR Art.5 / Art.32 posture.
- The CVE-monitoring process from design-004 has produced a checklist entry verifying no new `gen_ai.*` attribute keys carrying user content have been added since the pinned Strands version; OR if any have been added, they are in the `SCRUBBED_ATTR_KEYS` set.

## References

- **DEC-024** (whitepaper §3): TenantScopedPiiStore adapter. Orthogonal; this design reuses but does not modify the PII pipeline shape.
- **DEC-059** (`state/DECISIONS_APPEND.md`): Sonnet-based Bulgarian PII name scrubbing. Production-egress paths preserved; span path uses regex-only (sub-decision C, with strict-whitelist sidestepping the residue).
- **DEC-060** (`state/DECISIONS_APPEND.md`): Opus document intelligence at ingestion. Orthogonal.
- **DEC-063** (`state/DECISIONS_APPEND.md`): spaCy-on-EFS + Option X. The fallback `xx_ent_wiki_sm` model is loaded from EFS; design-003 inherits whatever model availability the existing PII pipeline has.
- **ADR-001** (`adr-001-strands-adoption.md`): caveat 2 (PII span scrubbing day-1). This design implements it.
- **Strands de-risking spike** (`claude_architect_lab/docs/spikes/strands-derisking-2026-04-29.md` §4.3 + §4.4): the empirical evidence that span content is PII-loaded by default.
- **`design-005-bedrock-guardrails-integration.md`**: Guardrails Phase 1 sequencing — implementation MUST land AFTER design-003's processor is in place (any guardrail-blocked or guardrail-modified response that passes through Strands is also captured in spans, so the same scrubbing rule applies).
- **`design-006-agent-py-migration.md`**: registration / boot sequence specifics; integration tests.
- **OpenTelemetry SDK `SpanProcessor` ABC**: https://opentelemetry-python.readthedocs.io/en/stable/sdk/trace.html#opentelemetry.sdk.trace.SpanProcessor (verify against pinned version in design-004).
