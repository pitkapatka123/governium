# Design-001 — `BedrockModel` ↔ `AnthropicModel` provider-swap killswitch mechanics

**Status:** DRAFT
**Authors:** backend-engineer (drafted 2026-05-03, S19)
**Sprint:** Sprint 2 W1
**Lens calibration:** **3-lens** (correctness + security + test-quality). Security sub-carve-out (`.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" sub-carve-out): authentication/authorization flow + tenant-isolation primitive + cryptographic primitive (HMAC scope unaffected, but the killswitch is the load-bearing security primitive guarding DEC-038's preserved fallback).

---

## Context

DEC-038 (`state/DECISIONS_APPEND.md` lines 221–233) specifies the `LLM_PROVIDER` env-var killswitch with a dormant Anthropic SDK fallback. Default is `"bedrock"`; `"anthropic"` flips to the dormant path. The architectural commitment per DEC-038's "why this matters" paragraph: a solo founder must be able to flip the killswitch from a phone, without an IDE, without coordinating, in response to a Bedrock incident.

Today (`feature/strands-spike` HEAD `c119483`, pre-migration), the killswitch is implemented in `contract_agent/llm_client.py::invoke()`:

```
if config.LLM_PROVIDER == "bedrock":
    return _invoke_bedrock(...)   # builds Anthropic-format dict + anthropic_version, calls bedrock-runtime.invoke_model
else:
    return _invoke_anthropic(...) # builds Anthropic-format dict (no anthropic_version), calls anthropic.Anthropic.messages.create
```

Both branches return Anthropic-format response dicts. Call sites (`agent.py`, `tools/orchestrator.py`, `data/reranker.py`) are provider-agnostic.

ADR-001 amends DEC-036 to allow Bedrock `converse` / `converse_stream` API access via Strands. Under Strands, the killswitch locus moves from the wire-format-builder branch in `llm_client.invoke()` to a **constructor swap at agent-construction time**. This design doc specifies the swap mechanics, the fallback preservation guarantee, and how DEC-038's "phone-flippable single env-var" property is preserved.

## Decision

The killswitch becomes a **constructor swap behind a factory function**. Provider selection happens once per Lambda cold-start (or per local invocation), at agent-construction time. Mid-conversation provider swaps are not supported and never have been.

### Sub-decision A — Factory function shape

A new function `contract_agent/llm_client.py::build_strands_model()` (name placeholder; design-006 may rename) returns a Strands `Model` subclass instance based on `config.LLM_PROVIDER`:

```
def build_strands_model() -> Model:
    if config.LLM_PROVIDER == "bedrock":
        return BedrockModel(
            model_id=config.MAIN_MODEL,        # "eu.anthropic.claude-opus-4-6-v1" (DEC-037)
            region_name="eu-central-1",         # literal — design-002 caveat
            # call-time guardrailConfig per design-005 sub-decision C
            # other constructor args per design-006
        )
    elif config.LLM_PROVIDER == "anthropic":
        return AnthropicModel(
            api_key=config.get_api_key(),       # Secrets Manager (DEC-020) in Lambda mode
            model=config.MAIN_MODEL_ANTHROPIC,  # "claude-opus-4-6" (DEC-037)
        )
    else:
        # Fail-closed per DEC-020: unrecognized provider raises, never falls back silently.
        raise ValueError(f"Unrecognized LLM_PROVIDER: {config.LLM_PROVIDER!r}")
```

The factory is called once at agent-construction. The constructed `Model` is passed to `Agent(model=...)`. Subsequent calls to `Agent.invoke(...)` route through whichever `Model` was bound at construction time.

### Sub-decision B — Fail-closed on unrecognized provider

The current `llm_client.invoke()` has an implicit `else` branch (the `if/else` falls through to the Anthropic path when `LLM_PROVIDER` is anything other than `"bedrock"`). This is a known weak posture — `LLM_PROVIDER=banana` silently routes to Anthropic instead of failing.

**The factory raises `ValueError` on any value other than the two documented values (`"bedrock"`, `"anthropic"`).** This is a posture upgrade aligned with DEC-020. A misspelled env var fails the Lambda init explicitly instead of degrading silently.

(The current `llm_client.invoke()` posture should also be upgraded for consistency, but that is design-006 territory — the lift-and-shift may delete `llm_client.invoke()` entirely and replace its call sites with `Agent(...).invoke(...)`, in which case the migration trivially picks up the new fail-closed posture.)

### Sub-decision C — `LLM_PROVIDER` env var stays the source of truth

DEC-038's "phone-flippable from the Lambda console" property requires that the killswitch be a single environment variable. This design preserves that:

- Lambda console → Configuration → Environment variables → `LLM_PROVIDER=anthropic` → Save → next cold-start picks up the new value.
- The `governium-{env}/anthropic-api-key` Secrets Manager secret stays provisioned (DEC-038 "DO NOT CHANGE" — and `lifecycle { prevent_destroy = true }` per DEC-038 architecture lockup, with per-secret KMS CMK per DEC-057). [Pass-2 P3 update: F08 — citation now points to load-bearing DECs DEC-038 + DEC-057, not the unrelated DEC-032 supersession note.]
- The `anthropic` package stays in `requirements.txt` as a **direct pin** (Pass-2 clarification — S09 P3). Strands' `AnthropicModel` depends on `anthropic` transitively, but we keep it as a DIRECT pin in our `requirements.txt` so that (a) version control over the dormant-path SDK is explicit at the Governium layer, not delegated to whatever Strands' transitive constraint resolves to, and (b) a CVE in `anthropic` triggers a Snyk alert against our direct dependency surface (faster signal than waiting for Strands to publish a new release with the bumped transitive). The lock file (design-004 Sub-decision B) captures both the direct pin and Strands' transitive constraint; pip's resolver checks they are compatible at install time.

**No silent flips.** No on-error fallback (DEC-020, DEC-038 "rejected alternatives — On-error automatic fallback"). No provider mixing within a conversation. The killswitch is an explicit admin action, full stop.

### Sub-decision D — Per-provider model resolution preserved (DEC-039)

DEC-039 (`state/DECISIONS_APPEND.md` lines 237–248) requires that the Art.50 disclosure stamp and the audit-record `model_id` field reflect the model ID actually used by the call. Today this is delivered by `llm_client.resolve_main_model()`, which returns `config.MAIN_MODEL` under `LLM_PROVIDER=bedrock` and `config.MAIN_MODEL_ANTHROPIC` under `LLM_PROVIDER=anthropic`.

`resolve_main_model()` stays unchanged. Its callers (`agent.py::_stamp_disclaimer`, `compliance.decorate_output`, `compliance.build_audit_record`) call it at call time. The migrated `agent.py` (design-006) carries forward those call sites verbatim.

The Strands `BedrockModel` exposes a `.model_id` attribute and the `AnthropicModel` exposes a `.model` attribute. We could read from the bound `Agent.model` directly, but routing through `resolve_main_model()` keeps the resolution logic centralized in one place (DEC-039 rationale: "future providers only require updating one function"). Design-006 may simplify this by reading `Agent.model.model_id` if both subclasses normalize the attribute name; this is a design-006 decision, not a design-001 lock.

### Sub-decision E — HMAC scope unaffected (DEC-034 / DEC-035)

The audit-record HMAC (DEC-034: keyed HMAC-SHA-256 over `content_hmac`) is computed in `compliance.py::_hmac_content()` AFTER the agent loop returns. The HMAC key (`governium-{env}/audit-hmac-key/{version}`, DEC-035) is fetched via `config.get_audit_hmac_key()`. None of this is touched by the killswitch flip — Strands does not interpose on the audit-record build path.

The `model_id` field stamped on the audit record (DEC-039) reflects the active provider. The HMAC field covers `content_hmac` which is computed over the response content, not the model identifier. A killswitch flip therefore produces audit records with a different `model_id` value but the same HMAC key version (`v1`) and the same HMAC scope. This is correct and intended.

The external-cache HMAC (DEC-042: separate key `external-cache-hmac-key/v1`) is also unaffected. External cache HMAC scope is the serialized cache payload only and lives in the external-search router code path, which is orthogonal to the agent-loop and the model provider.

### Sub-decision F — Tenant isolation unaffected

The provider swap happens at the model-binding layer. Tenant isolation primitives (collection-name construction in `data/contract.py`, S3 prefixes, DynamoDB partition keys, EFS access-point scoping) are unaffected by which provider is invoked. A killswitch flip preserves all tenant-scoping invariants.

## Consequences

**Positive:**
- Killswitch surface narrows: one factory function instead of an `if/else` body-builder branch.
- Fail-closed posture upgrade: unrecognized `LLM_PROVIDER` values now raise instead of silently routing to Anthropic.
- DEC-038's "phone-flippable" property preserved verbatim.
- DEC-039's per-provider model resolution preserved verbatim.
- HMAC scope and tenant isolation completely orthogonal to the swap.

**Negative:**
- `LLM_PROVIDER=anthropic` smoke testing requires real Anthropic API access. The current Anthropic SDK fallback has been dormant since the Bedrock migration (commit `5189334`-era); the killswitch flip has been a "we believe it works" claim, not a recently-exercised path. Sprint 2 must include a deliberate killswitch smoke (set `LLM_PROVIDER=anthropic` in dev → run handler → confirm response + audit-record + Art.50 stamp). Tracked in `design-006` §"Killswitch smoke."
- `AnthropicModel` constructor surface differs from direct `anthropic.Anthropic` SDK construction. Adapter glue (mapping our `config.get_api_key()` + `config.MAIN_MODEL_ANTHROPIC` into `AnthropicModel(api_key=..., model=...)`) is straightforward but is new code that has not been audited. Design-006 §"AnthropicModel adapter" specifies.
- The factory is called at agent-construction (typically Lambda cold-start). A per-invocation re-read of `LLM_PROVIDER` does NOT happen — a warm Lambda that has bound `BedrockModel` will continue using Bedrock until the container recycles. This is acceptable per the killswitch design (the operator flipping the env var implies a redeploy or a wait for warm-container expiry); but it should be called out so that a warm-Lambda incident is correctly diagnosed as "the swap will take effect on next cold-start, not immediately."

**Invariants preserved (verbatim):**
- DEC-019 zero-search keyword block — unaffected (lives in tool-filter / inline gate; not in `Model`).
- DEC-020 fail-closed — strengthened via sub-decision B.
- DEC-022 search cap at 4 — unaffected.
- DEC-034 / DEC-035 HMAC audit trail — unaffected (sub-decision E).
- DEC-037 EU cross-region inference profiles — unaffected via region pinning (design-002).
- DEC-038 `LLM_PROVIDER` killswitch — preserved at higher abstraction (this whole document).
- DEC-039 per-provider model resolution — preserved (sub-decision D).
- DEC-043 3-level killswitch hierarchy for external search — orthogonal.
- Tenant isolation primitives — orthogonal (sub-decision F).

**Invariants weakened:** none.

## Alternatives considered

### Mid-conversation provider swap

What it is: re-read `LLM_PROVIDER` on every `Agent.invoke(...)`; rebuild `Model` if it changed.

Why rejected: the current `llm_client.invoke()` already re-reads `config.LLM_PROVIDER` on every call (a side effect of Python module-level env-var re-read patterns). However, mid-conversation swaps would interleave audit records with different `model_id` stamps within a single conversation, complicating regulator-facing forensics. DEC-038's "explicit admin action" framing implies a deployment-level intervention, not a per-call configuration. Cold-start-bound is the cleaner semantic.

### Implicit fallback on Bedrock error to Anthropic

What it is: catch a `BedrockClientError` in the `Agent.invoke(...)` exception path; rebuild `Model` as `AnthropicModel`; retry once.

Why rejected: DEC-020 fail-closed; DEC-038 "rejected alternatives" enumerates this exact pattern. Silent provider flips during transient outages produce audit records with the wrong stamp, hide infrastructure problems, and violate the killswitch's "explicit admin action" property.

### Per-tenant `LLM_PROVIDER`

What it is: store the provider preference in DynamoDB per-tenant (similar to DEC-043's per-tenant external-search opt-in); read at agent-construction.

Why rejected: out of scope for Sprint 2. The current killswitch is a global incident-response lever; per-tenant routing is a different feature class (cost optimization, tenant-side preference). Worth considering post-beta if a tenant requests Anthropic-routed traffic for SCC-already-signed reasons; not load-bearing now.

### Drop the Anthropic dormant path entirely

What it is: delete `AnthropicModel` adapter, delete `MAIN_MODEL_ANTHROPIC`, delete `governium-{env}/anthropic-api-key`. Bedrock-only.

Why rejected: DEC-038 "DO NOT CHANGE." The dormant fallback is the load-bearing incident-response affordance. A solo founder cannot rely on AWS Bedrock 100% of the time. The maintenance cost (one more secret, one more SDK dependency, one more code path) is small relative to the cost of being unable to flip during a Bedrock regional incident.

## Open questions

1. **`AnthropicModel` constructor signature.** Strands docs at v1.37.0 specify `AnthropicModel(api_key: str, model: str, ...)`. If additional kwargs (`max_tokens`, `temperature`, etc.) need to be threaded, the factory grows. Tracked in `design-006`.

2. **Should `build_strands_model()` cache the constructed `Model` per-process?** Lambda warm-container reuse implies the function is called once per cold-start; subsequent invocations reuse the bound `Agent`. Caching is unnecessary at the factory level. Documented for clarity.

3. **`AnthropicModel` path's smoke-test plan.** The current dormant Anthropic SDK fallback has not been smoke-tested since the original Bedrock migration. Sprint 2 must include a deliberate `LLM_PROVIDER=anthropic` smoke in dev environment. Specifics: design-006 §"Killswitch smoke."

4. **Strands `Model` interface stability across SDK versions.** v1.37.0 is the current pin (caveat 3, design-004). If a future SDK upgrade changes the `Model` ABC signature, the factory needs an update. The CVE response process (design-004) is the primary monitor; integration tests on the killswitch path are the backstop.

## Test plan

> Per `.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" expectations.

### 1. Unit test category

- **`tests/test_strands_factory.py`** (NEW, M1 commit) — exercises factory branching across `LLM_PROVIDER` values:
  - **Test 1 — bedrock branch:** `LLM_PROVIDER=bedrock` → returns `BedrockModel` instance with `model_id == config.MAIN_MODEL` and `region_name == "eu-central-1"` (literal).
  - **Test 2 — anthropic branch:** `LLM_PROVIDER=anthropic` → returns `AnthropicModel` instance with `model == config.MAIN_MODEL_ANTHROPIC` and `api_key` resolved from `config.get_api_key()` (mock the Secrets Manager fetch).
  - **Test 3 — empty fail-closed:** `LLM_PROVIDER=` (empty) → raises `ValueError` (sub-decision B fail-closed posture upgrade).
  - **Test 4 — unrecognized fail-closed:** `LLM_PROVIDER=banana` (or any unrecognized non-empty value) → raises `ValueError`.
  - **Test 5 — region-pinning literal at construction:** under `LLM_PROVIDER=bedrock`, assert the `BedrockModel`'s constructor was called with the literal string `"eu-central-1"` for `region_name` (NOT a variable, NOT an env-var-resolved value). Locks design-002 caveat 1 at the factory boundary.
  - **Test 6 — guardrail env-var presence semantics at factory boundary:** under `LLM_PROVIDER=bedrock` + `BEDROCK_GUARDRAIL_ID` and `BEDROCK_GUARDRAIL_VERSION` set in the env, assert the factory still returns a `BedrockModel` constructed WITHOUT any `guardrail_*` constructor kwargs (per design-005 sub-decision C — call-time guardrailConfig, not constructor-bound). Under both env vars empty, assert the same: factory output identical regardless of env-var state. Locks the factory's "guardrails are not a factory concern" invariant.
  - Lower bound: ≥ 6 tests (per design-006 sub-decision F table) — the six tests above match the lower bound exactly. Additional negative-branch / parameterized tests may be added (e.g., a parameterized list of unrecognized provider strings — see "Regression test" category below).
- **`tests/test_resolve_main_model.py`** (forward-pointer per design-006's Sub-decision G test-naming convention — may be created at M4 implementation time as a new file OR added to an existing `tests/test_llm_client.py::TestResolveMainModel` class) — `resolve_main_model()` returns `config.MAIN_MODEL` under bedrock mode and `config.MAIN_MODEL_ANTHROPIC` under anthropic mode. Sub-decision D invariant.

### 2. Integration test category

- **`tests/test_killswitch_smoke.py`** (NEW per design-006 sub-decision H.1) — mock-based integration: flip `LLM_PROVIDER` via `monkeypatch.setenv`; reload `contract_agent.config`; invoke `handle_message`; assert response carries Art.50 stamp with the Anthropic model ID, audit record's `model_id` field reflects Anthropic model ID, HMAC field non-empty under DEC-035 `v1`, no Bedrock client constructed (mock side-effect).
- **Live-credential smoke (sub-decision H.2 in design-006, NOT part of this design's test surface)** — operator-driven Sprint 2 W2 deliverable; out-of-scope for design-001's CI test suite.

### 3. Regression test (catches drift / future weakening)

- **Fail-closed posture lock-in:** `tests/test_strands_factory.py` includes a parameterized test over a list of unrecognized provider strings (`""`, `"banana"`, `"BEDROCK"` (case mismatch), `"openai"`, `None`-ish if applicable) — each MUST raise `ValueError`. Locks the upgrade against a future regression that re-introduces an implicit-Anthropic-fallback else branch.
- **DEC-038 secret persistence:** an infra-side regression test (cicd-engineer territory) asserts `governium-{env}/anthropic-api-key` Secrets Manager secret has `lifecycle.prevent_destroy = true` and is NOT removed by `terraform plan` on any branch. Cross-territory dependency; flagged here for traceability.
- **`anthropic` package direct-pin lock-in:** `scripts/check-strands-pin.sh` (or a sibling script) extends to assert `anthropic==X.Y.Z` is present as a direct pin in `requirements.txt`. Locks the S09 P3 clarification.

### 4. Negative test (failure mode)

- `LLM_PROVIDER=banana` raises (per unit test category above).
- Mid-conversation provider swap is not supported (alternative-considered) — no test exists because the SDK does not expose the affordance; the absence of a swap-mid-conversation API is the lock.
- Implicit-fallback-on-Bedrock-error is not implemented — no test exists; the absence of an exception-handler-that-rebuilds-as-Anthropic in the migrated code path is the lock.

### 5. Phase-boundary game-day assertion

- Sprint 2 close: the killswitch-active live smoke (design-006 sub-decision H.2) MUST have been executed against the dev environment with operator GO recorded in the session note. A NO-GO is a phase-boundary blocker.
- The factory's fail-closed posture upgrade (sub-decision B) MUST be reflected in the audit-record verifier tests passing under all four `LLM_PROVIDER` value classes (bedrock / anthropic / unrecognized / empty).
- The DEC-038 "phone-flippable" property MUST be operator-verifiable: a documented runbook entry (`docs/RUNBOOK.md` or its successor) describes the Lambda-console flip procedure verbatim.

## References

- **DEC-020** (whitepaper §3): fail-closed posture. Strengthened by sub-decision B.
- **DEC-034** (`state/DECISIONS_APPEND.md`): keyed HMAC audit trail. Unaffected (sub-decision E).
- **DEC-035** (`state/DECISIONS_APPEND.md`): versioned HMAC key rotation. Unaffected (sub-decision E).
- **DEC-036** (`state/DECISIONS_APPEND.md`): Bedrock `invoke_model`. **AMENDED** by ADR-001.
- **DEC-037** (`state/DECISIONS_APPEND.md`): EU cross-region inference profiles. Preserved via design-002.
- **DEC-038** (`state/DECISIONS_APPEND.md`): `LLM_PROVIDER` killswitch + dormant Anthropic SDK. Load-bearing for this design doc.
- **DEC-039** (`state/DECISIONS_APPEND.md`): per-provider model resolution. Preserved (sub-decision D).
- **DEC-042** (`state/DECISIONS_APPEND.md`): external cache HMAC separate key. Orthogonal.
- **DEC-043** (`state/DECISIONS_APPEND.md`): 3-level killswitch hierarchy for external search. Orthogonal.
- **ADR-001** (`adr-001-strands-adoption.md`): the parent ADR locking DEC-036 amendment.
- **`design-002-region-pinning.md`**: caveat 1 implementation, threaded into the factory's `BedrockModel` construction.
- **`design-005-bedrock-guardrails-integration.md`**: Guardrails per-request `guardrailConfig` injection at the agent-construction site.
- **`design-006-agent-py-migration.md`**: lift-and-shift mechanics, including the killswitch smoke plan.
- **Strands de-risking spike** (`claude_architect_lab/docs/spikes/strands-derisking-2026-04-29.md`): empirical foundation.
