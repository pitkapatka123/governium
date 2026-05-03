# ADR-001 — Adopt Strands Agents framework for the agent loop; amend DEC-036 to allow Bedrock `converse` / `converse_stream`

**Status:** DRAFT (locks Sprint 2 W1 design; pending claude.ai web round-trip for DEC-036 amendment + WP §3 ADR #15 update)
**Authors:** backend-engineer (drafted 2026-05-03, S19)
**Sprint:** Sprint 2 W1 (Strands integration sprint kickoff)
**Lens calibration:** **3-lens** (correctness + security + test-quality). DEC amendment carve-out (`.claude/rules/orchestration.md` §"Phase-calibrated audit discipline" carve-out #2) AND security sub-carve-out (auth/safety boundary — provider swap touches the killswitch wiring per DEC-038, the audit-record HMAC scope per DEC-034/035, and the Art.50 disclosure surface per DEC-039).

---

## Context

The current `contract_agent/agent.py` (1301 LOC) implements the agent loop directly: tool definitions assembled in `_get_tools_for_call`, `llm_client.invoke()` called in a turn loop, tool dispatch via `execute_tool`, message-history walking via `_max_confidence_seen` / `_count_search_calls`, etc. The loop carries every load-bearing security invariant in the codebase: DEC-019 zero-search keyword block, DEC-022 search cap at 4, DEC-047 5-condition escalation gate + dispatcher re-check, DEC-048 confidence walking, DEC-050 trust-boundary wrapping enforcement, and (since DEC-039) per-provider model resolution for Art.50 disclosure + audit-record stamping.

This is hand-rolled infrastructure. The Strands Agents SDK ships the same primitives (Agent loop, tool decorator, BedrockModel adapter, OTel-instrumented spans, plugin hooks for cross-cutting concerns) under an Apache-2.0 license. The Sprint 2 plan (per `docs/beta-definition-and-ship-plan.md` and S18 WU-16/WU-17 narrative in `state/sessions/2026-04-26-session18.md`) commits to migrating the agent loop onto Strands so that:

1. **Killswitch flips become a one-line provider swap** — `BedrockModel(...)` ↔ `AnthropicModel(...)` instead of the current branching in `llm_client.invoke()`.
2. **Plugin architecture absorbs cross-cutting concerns** — tool-call audit logging, OTel span emission, retry policy, Bedrock Guardrails wiring become first-class plugins instead of inline branches in `agent.py`.
3. **The agent loop's blast radius shrinks** — the 1301-LOC `agent.py` collapses toward a few hundred lines of business logic (gate predicates, message-history walking, search-cap accounting) wrapped around the SDK's loop.
4. **Bedrock Guardrails Phase 1** (S18 WU-17 decision A) integrates via per-request `guardrailConfig` on `Agent.invoke(...)` — design-005 sub-decision C locks call-time semantics (not a constructor argument).

The Strands de-risking spike at `claude_architect_lab/docs/spikes/strands-derisking-2026-04-29.md` (commits `4a38c01` + `c119483` on `feature/strands-spike`) ran the SDK at v1.37.0 against the Governium model IDs in eu-central-1 and verified four claims:

- **Zero phone-home** at import time and during agent construction (`strace` traced zero non-AWS `connect()` syscalls on the Bedrock path).
- **Telemetry exporters are opt-in** — no `OTEL_EXPORTER_OTLP_ENDPOINT` auto-pickup; user must call `StrandsTelemetry().setup_otlp_exporter()` explicitly.
- **Framework cold-init `init_total_ms` p95 = 522 ms** (well under the operator-set 15 s P0 cold-start threshold for framework cost).
- **OTel span attributes serialize the full message history, system prompt, tool inputs, and tool outputs** — a PII-loaded surface that is dormant by default but activates the moment any exporter is registered.

The spike returned a **CONDITIONAL GO** with four risks: (1) DEC-036 conflict (Strands calls `converse` / `converse_stream`, not `invoke_model`); (2) PII-loaded telemetry surface; (3) auto-on telemetry off (a safe default that we must not regress); (4) container-emulator caveats (Sprint 2 must re-bench on real Lambda). This ADR resolves risk #1; the sibling design docs resolve risks #2–#4.

This ADR is the architectural lock. Risks #2–#4 are carried by `design-001` through `design-005`. The lift-and-shift mechanics for `agent.py` are carried by `design-006`.

## Decision

**Adopt Strands Agents SDK v1.37.0 as the agent-loop framework for `contract_agent/agent.py`.** The migration is lift-and-shift (per operator pushback on the staged-migration alternative — see §Alternatives considered below). All security invariants enumerated above (DEC-019, -022, -034, -035, -038, -039, -043, -047, -048, -050) move from inline-in-`agent.py` to a combination of (a) Strands plugin hooks for cross-cutting concerns and (b) Strands tool-decorator wrappers for per-tool behavior. None weaken; all preserve.

### Sub-decision A — DEC-036 amendment

**DEC-036 ("Bedrock uses `invoke_model`, NOT `converse`") is amended to allow `converse` / `converse_stream` API access via Strands `BedrockModel`.** The amendment is **Option A** in the S18 WU-16/WU-17 deliberation (`state/sessions/2026-04-26-session18.md`); the operator confirmed Option A at S18 WU-17 (locked decision per `state/DECISIONS_APPEND.md` carry-forward). The old DEC-036 rationale ("zero request translation in any killswitch wrapper") is preserved at a higher level of abstraction: the Strands SDK provides per-provider `Model` subclasses (`BedrockModel`, `AnthropicModel`, etc.) that each handle their own request-shape translation behind a uniform `Model` interface. The killswitch flip — formerly a wire-format branch in `llm_client.invoke()` — becomes a constructor swap at agent-construction time. Zero translation logic in our code.

**Authoring note for the amendment:** the DEC-036 entry in `state/DECISIONS_APPEND.md` lines 190–202 stays in the file as historical record. A new entry (or an "Amended 2026-05-XX" addendum block, mirroring the DEC-040 / DEC-032 supersession patterns) records: (a) the API change from `invoke_model` to `converse` / `converse_stream`; (b) the killswitch's new locus (`Agent.model = BedrockModel(...)` ↔ `AnthropicModel(...)`); (c) the wire-format-parity invariant moves from "we build identical request bodies in our code" to "we accept that each `Model` subclass owns its own wire format, in exchange for a thinner killswitch." The operator authors the amendment text at the next claude.ai web round-trip; this design doc is the engineering side of the brief.

The whitepaper §3 ADR #15 is also amended (operator territory at next round-trip) — the line "`invoke_model` API, NOT `converse` (DEC-036)" updates to reflect the Strands abstraction.

### Sub-decision B — Provider matrix and killswitch locus

| Provider | Strands `Model` subclass | Wire API | Used for |
|---|---|---|---|
| Bedrock (default) | `BedrockModel(model_id=..., region_name="eu-central-1", ...)` | `converse` / `converse_stream` | Production. `LLM_PROVIDER=bedrock` per DEC-038. |
| Anthropic (dormant) | `AnthropicModel(api_key=..., model=...)` | direct Anthropic Messages API | Killswitch fallback. `LLM_PROVIDER=anthropic` per DEC-038. Preserved per DEC-038 "DO NOT CHANGE." |

The provider swap mechanics are detailed in `design-001-bedrock-model-killswitch.md`. Critical invariant: **`LLM_PROVIDER` env var stays the source of truth.** No silent fallback; admin action is the only path to flip the killswitch. DEC-020 fail-closed posture preserved.

### Sub-decision C — Three caveats locked for downstream design

The three caveats below are non-negotiable for any `BedrockModel` construction in production code. They appear here verbatim as the architectural lock; sibling design docs implement them:

1. **Region pinning explicit:** `BedrockModel` MUST be constructed with `region_name="eu-central-1"` (literal string, not env-var-resolved at runtime, not omitted). DEC-037 EU data residency invariant — the Bedrock `boto3` client built by Strands MUST target `eu-central-1` so it routes through the EU cross-region inference profiles (`eu.anthropic.claude-opus-4-6-v1`, `eu.anthropic.claude-sonnet-4-6`). A misconfigured or omitted region drops the request to the SDK's default region resolution chain (env var → `~/.aws/config` → IMDS), which on a non-eu Lambda or developer workstation could route to `us-east-1` and silently violate Schrems II. Implementation: `design-002-region-pinning.md`.

2. **PII span scrubbing day-1:** A `PiiScrubbingSpanProcessor` MUST be installed BEFORE any OTLP / X-Ray exporter is registered. This is **Phase 1 mandatory** per S18 WU-17 decision B (OTEL+X-Ray Phase 1 with mandatory PII scrubbing). Strands serializes the full message history + system prompt + tool inputs + tool outputs into span attributes (spike §4.3). With no scrubber, every uploaded contract paragraph and every reranked chunk leaks to whichever observability backend the exporter targets — a GDPR Art.5 / Art.32 incident on day one. Implementation: `design-003-pii-span-scrubbing.md`.

3. **Strands version-pin discipline:** `requirements.txt` pins `strands-agents==1.37.0` (or operator-confirmed latest stable at first migration commit) with no `~=` or `>=` floating constraint. GitHub security-advisory subscription on the `strands-agents/sdk-python` repository. CVE response process: any HIGH/CRITICAL advisory triggers a manual review + a deliberate version bump in a dedicated commit (no auto-upgrade in CI). Rationale: the SDK is a new dependency surface in our agent loop; uncontrolled upgrade introduces behavior drift exactly where DEC-019 / DEC-022 / DEC-047 / DEC-050 invariants live. Implementation: `design-004-version-pin-discipline.md`.

### Sub-decision D — Lift-and-shift, not staged migration

The staged-migration alternative (run new Strands path in shadow mode for N weeks, compare outputs, gradually shift traffic) was rejected by the operator. Rationale: pre-beta with zero customers, three synthetic tenants, no live traffic to "shadow-mirror" against. The cost of standing up a parallel infrastructure and a comparison harness exceeds the cost of a clean cutover with a hard reroll path (`feature/strands-spike` branch preserved; Bedrock `LLM_PROVIDER=anthropic` killswitch preserved; DEC-038 dormant Anthropic SDK path preserved). Implementation mechanics: `design-006-agent-py-migration.md`.

## Consequences

**Positive:**
- The agent-loop blast radius shrinks. The migrated `agent.py` carries business logic (gate predicates, message-history walking, search-cap accounting) wrapped around an SDK loop instead of carrying the loop itself. Future SDK improvements (new providers, new tool primitives, new observability hooks) flow in via dependency updates.
- The killswitch becomes simpler. A constructor swap is dramatically easier to reason about than the current `llm_client.invoke()` branching that builds two near-identical request bodies. Audit surface narrows.
- Bedrock Guardrails (S18 WU-17 decision A) integrates as a per-request `guardrailConfig` injection at the agent-construction site, not as a constructor argument (per design-005 sub-decision C), instead of as a custom Bedrock client wrapper.
- Plugin architecture absorbs DEC-039 (per-provider model resolution), DEC-022 (search cap accounting), DEC-050 (trust-boundary wrapping enforcement at tool-result-emit time) into clean cross-cutting hooks. Inline branches in `agent.py` collapse.
- OpenTelemetry span emission is built-in. With the PII scrubber in front, observability becomes available at minimal incremental cost.

**Negative:**
- **DEC-036 amendment is required.** A binding decision is being changed. The amendment is on-record and operator-authored at next round-trip; this ADR is the engineering deliberation that supports it. The amendment must read clearly: this is a higher-level abstraction of the same architectural commitment, not a weakening.
- **+~290 ms cold-init `init_total` framework cost** per the spike — Strands import + `BedrockModel` construction adds ~290 ms vs `boto3` alone (398 ms vs 113 ms imports). This is not a P0 cold-start threshold breach (15 s threshold applies to the full cold-invoke wall-clock; framework `init_total` p99 = 575 ms is comfortably under). Sprint 2 must re-bench on real Lambda to confirm. Tracked as a known cost in `design-006-agent-py-migration.md` §"Cold-start budget."
- **+~20 MiB peak container memory** (Strands SDK + OTel API/SDK + transitive `pydantic` + `httpx` from `mcp` default dep). Below practical Lambda memory floors; tracked.
- **OTel-emitted spans carry full message content by default.** This is a security-critical surface that the `PiiScrubbingSpanProcessor` (design-003) MUST address before any exporter is wired. Failing to land design-003's processor before any OTLP / X-Ray endpoint is configured is a P0 incident. Lock-in: design-005 (Bedrock Guardrails) is sequenced AFTER design-003 in implementation order.
- **Bedrock `converse` / `converse_stream` use case is broader than `invoke_model`.** The wire-format invariant in DEC-036 is amended (sub-decision A). The killswitch architecture migrates from "wire-format parity" to "abstraction parity behind the `Model` interface." If a future provider lacks a Strands `Model` subclass, we'd need to write one — but this is a strictly higher abstraction than writing a per-provider wire-format branch in our `llm_client.invoke()`.
- **New dependency surface.** `strands-agents` + transitive `mcp`, `pydantic`, `httpx`, `opentelemetry-*` packages enter the supply chain. CVE monitoring (sub-decision C, design-004) is the mitigation. Snyk + SonarCloud already run in CI per the existing pipeline.

**Invariants preserved (verbatim):**

- **DEC-019** zero-search keyword block — moves from `agent.py:_get_tools_for_call` into a Strands plugin hook OR stays inline in the migrated `agent.py` (design-006 §"Zero-search invariant" specifies). Either way, the keyword-substring check still runs before any `search_contract` tool is dispatched. The defense-in-depth banned-token allowlist (per DEC-019 + DEC-031 + DEC-056 enumerated tokens) is preserved unchanged.
- **DEC-020** fail-closed — the `Model.invoke` failure mode is "raise"; the agent loop's existing exception-handling path catches and produces a fail-closed audit record. No silent fallback. No on-error provider swap.
- **DEC-022** search cap at 4 (+4 internal for event workflows) — tracked via the existing `_count_search_calls` walker; in the migrated path this becomes a Strands tool-filter hook that drops `search_contract` from the tool list once the cap is reached. Behavior identical.
- **DEC-023** system prompt YAML — passed into `Agent(system_prompt=...)` by reading `prompts/system_prompt.yaml` exactly as today. No f-strings; no project data injection.
- **DEC-024** TenantScopedPiiStore adapter — orthogonal to the agent loop. Unchanged.
- **DEC-025** erasure order — handler-level concern (`erasure_handler`), not agent-loop. Unchanged.
- **DEC-034 / DEC-035** HMAC audit trail — the audit-record build path (`compliance.build_audit_record`) is called AFTER the agent loop returns. Strands does not touch this surface. HMAC scope unchanged.
- **DEC-036** — **AMENDED** per sub-decision A. The amendment is the load-bearing decision of this ADR.
- **DEC-037** EU cross-region inference profiles — preserved via `region_name="eu-central-1"` (caveat 1) and unchanged model ID strings. Implementation: `design-002`.
- **DEC-038** `LLM_PROVIDER` killswitch — preserved at higher abstraction (sub-decision B). The dormant Anthropic SDK path is replaced by the `AnthropicModel` Strands `Model` subclass. The `governium-{env}/anthropic-api-key` Secrets Manager secret stays provisioned. The `LLM_PROVIDER` env var stays the source of truth. Implementation: `design-001`.
- **DEC-039** per-provider model resolution for disclosure + audit — preserved. The migrated `agent.py` calls `llm_client.resolve_main_model()` (or its Strands-era equivalent) at disclosure-stamp time and audit-record-build time. Implementation: `design-001` and `design-006`.
- **DEC-041** SSRF URL allowlist + DNS defense — orthogonal to the agent loop (lives in `data/external/base.py`). Unchanged.
- **DEC-043** 3-level killswitch hierarchy for external search — orthogonal. Unchanged.
- **DEC-047** 5-condition escalation gate + dispatcher re-check — preserved. The 5-condition predicate moves from `_get_tools_for_call` into a Strands tool-filter plugin OR stays inline (design-006 specifies). The dispatcher re-check moves into the Strands `@tool`-decorated function's first-line guard. Both layers preserved (defense-in-depth).
- **DEC-048** confidence walking via `_max_confidence_seen` — preserved unchanged. Walks the conversation message history regardless of whether the loop is hand-rolled or Strands-driven.
- **DEC-050** trust-boundary XML wrapping — orthogonal to the agent loop (lives in `data/external/router.py`). Unchanged. Strands tool results pass through the same router code path.
- **DEC-059** multilingual PII scrub — orthogonal (lives in `data/pii.py` + `data/external/pii_llm.py`). Unchanged.
- **DEC-060** Opus document intelligence at ingestion — orthogonal (lives in `data/ingest.py`). Unchanged.
- **DEC-062** Sonnet classifier — supersedes DEC-049 (substring keyword match). Strands-agnostic. Unchanged.

**Invariants explicitly weakened:** none. The only DEC being amended is DEC-036, and the amendment is a higher-level abstraction of the same architectural intent (zero per-call wire-format translation in our code; abstracted at the `Model` interface boundary instead of at the `invoke_model` body-builder boundary).

## Alternatives considered

### Direct Anthropic SDK + custom agent loop (the status quo)

What it is: keep the current `llm_client.invoke()` Bedrock-or-Anthropic branching; keep the hand-rolled agent loop in `agent.py`.

Why rejected:
- The hand-rolled loop has accumulated 1301 LOC of tightly-coupled tool dispatch, message-history walking, gate predicates, and disclosure-stamping. Every new feature (Bedrock Guardrails, OTel observability, retry policy refinement) adds another inline branch.
- The killswitch wire-format-parity invariant (the original DEC-036 rationale) is genuinely costly to maintain — the Bedrock branch and the Anthropic branch in `llm_client.invoke()` build near-identical-but-not-identical request bodies, and any drift introduces a regression that DEC-039's audit-record fix had to chase.
- Bedrock Guardrails integration (S18 WU-17 decision A) would require custom wrapper code on the existing Bedrock client. Strands provides this via the call-builder extensibility hook (per design-005 sub-decision C — call-time `guardrailConfig` injection per request, NOT constructor-bound).
- OTel observability would require a from-scratch instrumentation layer. Strands ships this as a built-in surface (with the PII risk we're locking caveat #2 against).

### LangChain agent framework

What it is: adopt LangChain's `AgentExecutor` + `BedrockChat` chain primitives.

Why rejected:
- LangChain's abstraction surface is broader (chains, memories, retrievers, document loaders) and not all of it is needed; the unused surface is dead-weight maintenance.
- LangChain's release cadence is aggressive and breaking-change-prone. Pinning a version is doable but the upgrade pressure is higher than Strands at v1.37.0.
- LangChain's instrumentation defaults are less explicit. The PII surface is harder to characterize.
- The Strands de-risking spike was scoped to Strands. A LangChain spike would be its own multi-day effort.

### Raw Bedrock Runtime + custom plugin layer

What it is: keep `boto3.client("bedrock-runtime")` + `invoke_model`; build our own plugin layer (audit logging, retry policy, OTel instrumentation, etc.) on top.

Why rejected:
- We'd be reinventing Strands. The plugin architecture is the load-bearing reason to adopt the framework, not the Bedrock client itself.
- The dormant Anthropic fallback would still need its own code path; the unification benefit Strands provides via `Model` subclasses would be lost.
- Maintenance burden long-term: every cross-cutting concern (Guardrails, OTel, retry, tool-call audit) would be Governium-bespoke.

### Staged migration with shadow-mode comparison

What it is: deploy the Strands path alongside the existing path; mirror traffic; compare outputs over N weeks; cut over only after confidence is established.

Why rejected: operator pushback per S18 WU-17 deliberation. Pre-beta with zero customers, three synthetic tenants, no live traffic. The shadow-mode harness costs more to build than the migration costs to do cleanly. Reroll path (`feature/strands-spike` branch + DEC-038 `LLM_PROVIDER=anthropic` killswitch) is the actual safety net.

## Open questions

1. **Plugin vs inline locus for DEC-019 / DEC-022 / DEC-047 / DEC-048 invariants.** Each can live either as a Strands plugin hook (clean separation; SDK-aware) or as inline business logic in the migrated `agent.py` (smaller diff; less SDK surface to learn). Decision deferred to `design-006-agent-py-migration.md` per-invariant. The defaults this ADR locks: invariants that are SDK-call-time decisions (tool filtering, retry policy, tool dispatch re-check) lean toward plugins; invariants that are conversation-history walks (search-cap counting, confidence walking, gate predicate) lean toward inline business logic in the migrated `agent.py`. Final per-invariant choice in design-006.

2. **`AnthropicModel` API parity with current dormant fallback.** The current dormant path uses `anthropic.Anthropic.messages.create(...)`. Strands `AnthropicModel` wraps the same SDK but its constructor / invocation surface is its own. Verifying the killswitch flip is functionally complete (audit-record stamps, tool-call re-dispatch, error handling) requires a smoke test under `LLM_PROVIDER=anthropic` after migration. Tracked in `design-006`. Worst case: design-006 carves the killswitch flip into a follow-up commit if the API parity is non-trivial.

3. **Bedrock Guardrails policy authoring.** Sub-decision related: we adopt Bedrock Guardrails Phase 1 in W1 (S18 WU-17 decision A). The actual policy ID (DENY / WARN topic taxonomy, sensitive-data rules, etc.) is operator-authored. Implementation specifics: `design-005-bedrock-guardrails-integration.md`. This ADR locks the integration mechanism; the policy content is its own deliberation.

4. **Cold-start budget on real Lambda.** The spike ran in RIE on a workstation. Sprint 2 must re-bench on real Lambda (post-deploy in dev environment) before any SLA / latency budget references the Strands cost. Tracked in `design-006` §"Cold-start budget."

5. **Test impact.** The current pytest baseline is 757 tests (per `state/STATUS_UPDATE.md` last update). The migration will rewrite some test fixtures (Strands `Agent` is a different mock target than the current `llm_client.invoke()` patch sites). Estimating the impact requires reading every test that mocks `llm_client.invoke` or asserts against tool-dispatch shape. Detailed accounting: `design-006` §"Test impact."

## Test plan

> Per `.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" expectations. ADR-001 is the architectural lock; concrete test invariants live in the sibling design docs (`design-001` through `design-006`). This section enumerates the lock-in tests for ADR-001's DEC-036 amendment and its three caveats.

### 1. Unit test category

- The DEC-036 amendment is verified at code-level by `tests/test_strands_factory.py` (design-001) — the factory constructs `BedrockModel` (which calls `converse_stream` per the SDK) instead of the legacy `boto3.client("bedrock-runtime").invoke_model(...)` path. The wire-format-parity invariant moves from "we build identical request bodies" (legacy DEC-036) to "each `Model` subclass owns its own wire format" (amended).
- Caveat 1 (region pinning) → `tests/test_strands_region_pinning.py` (design-002).
- Caveat 2 (PII span scrubbing) → `tests/test_pii_scrubbing_span_processor.py` (design-003).
- Caveat 3 (version-pin discipline) → `scripts/check-strands-pin.sh` (design-004 sub-decision F) + `tests/test_strands_pin_format.py` (NEW; asserts `requirements.txt` has exactly one line matching `^strands-agents==[0-9]+\.[0-9]+\.[0-9]+$`).

### 2. Integration test category

- M5 end-to-end integration test (`tests/test_strands_agent_integration.py` per design-006) is the load-bearing integration confidence for the amendment as a whole — it exercises the migrated `agent.py` against the new SDK surface end-to-end.
- The Strands de-risking spike's no-phone-home script (`scripts/strands-no-phone-home-check.sh` per design-004 sub-decision E) re-runs at every Strands version bump as a regression smoke.

### 3. Regression test (catches drift / future weakening)

- The DEC-031 + DEC-056 brand regression wall scans every file under `claude_architect_lab/` for banned tokens. The migration's new modules (`contract_agent/telemetry/`, `contract_agent/tools/strands_adapters.py`) and the new design-doc directory (`claude_architect_lab/docs/strands-integration/`) are scanned automatically; no allowlist additions.
- Pin-format CI gate (`scripts/check-strands-pin.sh`, design-004 sub-decision F) blocks any future PR that floats the Strands pin.
- The audit-record HMAC scope (DEC-034 / DEC-035) is unchanged by the amendment; verifier tests against pre-migration audit records continue to pass after the amendment lands.

### 4. Negative test (failure mode)

- `LLM_PROVIDER=banana` raises `ValueError` at factory construction (design-001 sub-decision B; tested in `tests/test_strands_factory.py`).
- A `BedrockModel` constructed without `region_name="eu-central-1"` is rejected by `tests/test_strands_region_pinning.py` (caveat 1 enforcement).
- A telemetry boot path that registers an exporter BEFORE the PII scrubber fails `tests/test_pii_scrubbing_span_processor.py::test_registration_order_regression` (caveat 2 enforcement).
- A `requirements.txt` with `strands-agents>=1.37.0` (or any non-exact-equality form) fails `scripts/check-strands-pin.sh` (caveat 3 enforcement).

### 5. Phase-boundary game-day assertion

At Sprint 2 close, the full 4-lens audit fires on the M1–M6 commit range. The assertions:

- **Correctness:** the DEC-036 amendment text in `state/DECISIONS_APPEND.md` (operator-authored at next claude.ai web round-trip) accurately reflects the implementation. The whitepaper §3 ADR #15 update similarly reflects.
- **Security:** the three caveats are implemented and verified by their respective test files. The killswitch flip has been live-tested (design-006 sub-decision H.2 smoke).
- **Performance:** real-Lambda cold-init re-bench (design-006 sub-decision E) confirms the ~290 ms framework delta is stable.
- **Test quality:** the lower-bound test counts in design-006 sub-decision F are met.

## References

- **DEC-019** (`regulatory_sources/Governium_WhitePaper_v1_6.md` §3): zero brand/training-knowledge keyword block. Preserved.
- **DEC-020** (whitepaper §3): fail-closed Secrets Manager + Bedrock. Preserved.
- **DEC-022** (whitepaper §3): search cap at 4. Preserved.
- **DEC-023** (whitepaper §3): system prompt YAML. Preserved.
- **DEC-034** (`state/DECISIONS_APPEND.md`): keyed HMAC audit trail. Preserved.
- **DEC-035** (`state/DECISIONS_APPEND.md`): versioned HMAC key rotation. Preserved.
- **DEC-036** (`state/DECISIONS_APPEND.md`): Bedrock `invoke_model` mandate. **AMENDED by this ADR (sub-decision A).**
- **DEC-037** (`state/DECISIONS_APPEND.md`): EU cross-region inference profiles. Preserved (caveat 1 / `design-002`).
- **DEC-038** (`state/DECISIONS_APPEND.md`): `LLM_PROVIDER` killswitch + dormant Anthropic SDK. Preserved at higher abstraction (`design-001`).
- **DEC-039** (`state/DECISIONS_APPEND.md`): per-provider model resolution in disclosure + audit. Preserved (`design-001`, `design-006`).
- **DEC-043** (`state/DECISIONS_APPEND.md`): 3-level killswitch hierarchy for external search. Orthogonal; unchanged.
- **DEC-047** (`state/DECISIONS_APPEND.md`): 5-condition escalation gate + dispatcher re-check. Preserved (`design-006`).
- **DEC-048** (`state/DECISIONS_APPEND.md`): confidence walking. Preserved unchanged.
- **DEC-050** (`state/DECISIONS_APPEND.md`): trust-boundary XML wrapping. Orthogonal; unchanged.
- **ADR #15** (whitepaper §3): LLM access via AWS Bedrock in eu-central-1. Amended (operator territory at next round-trip).
- **Strands de-risking spike** (`claude_architect_lab/docs/spikes/strands-derisking-2026-04-29.md`, commits `4a38c01` + `c119483` on `feature/strands-spike`): the empirical foundation this ADR rests on.
- **S18 WU-16 / WU-17 narrative** (`state/sessions/2026-04-26-session18.md`): the operator-locked decisions A/B/C/D for Sprint 2 sequencing.
- **Sibling design docs:** `design-001-bedrock-model-killswitch.md`, `design-002-region-pinning.md`, `design-003-pii-span-scrubbing.md`, `design-004-version-pin-discipline.md`, `design-005-bedrock-guardrails-integration.md`, `design-006-agent-py-migration.md`.
