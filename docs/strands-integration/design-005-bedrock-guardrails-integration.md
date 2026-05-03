# Design-005 — Bedrock Guardrails integration via Strands `BedrockModel(guardrail_id=...)` (Phase 1)

**Status:** DRAFT
**Authors:** backend-engineer (drafted 2026-05-03, S19)
**Sprint:** Sprint 2 W1
**Lens calibration:** **3-lens** (correctness + security + test-quality). Security sub-carve-out (`.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" sub-carve-out item d — authentication/authorization flow + safety boundary). Bedrock Guardrails are a content-safety boundary AND a regulator-facing artifact; a misconfigured Guardrails policy weakens the Art.50 disclosure surface (DEC-039) and the trust-boundary wrapping invariant (DEC-050). The implementation locus is also where killswitch wiring (DEC-038) intersects with guardrail-blocked response handling.

---

## Context

S18 WU-17 decision A (per `state/sessions/2026-04-26-session18.md` and the carry-forward in `state/sessions/2026-05-03-session19.md`) commits to shipping Bedrock Guardrails Phase 1 in Sprint 2 W1. Bedrock Guardrails (`aws_bedrock_guardrail` Terraform resource) is AWS's content-safety policy framework: tenant-administered or central-administered topic deny-lists, sensitive-data redaction patterns, profanity filters, prompt-injection heuristics, etc. The policy is identified by a Guardrail ID + version pair, and it is applied per-Bedrock-call by passing the IDs to the Bedrock Runtime API.

In the pre-Strands code path, applying a guardrail to `boto3.client("bedrock-runtime").invoke_model(...)` requires passing `guardrailIdentifier` and `guardrailVersion` kwargs at call time (per the Bedrock Runtime API surface). That has not been wired in the existing `llm_client._invoke_bedrock()`.

Under Strands, the agent loop's underlying call surface is `bedrock-runtime.converse_stream(...)` (per the DEC-036 amendment in ADR-001 sub-decision A). The Bedrock Runtime API exposes guardrails via the **call-time `guardrailConfig` field** on `converse` / `converse_stream`, which carries `guardrailIdentifier` + `guardrailVersion` per call. Strands' `BedrockModel` provides hooks (per the SDK's documented call-builder extensibility points) to inject this `guardrailConfig` per request.

**Pass-2 correction (post-Pass-1 audit F01 P1):** an earlier draft of this design proposed wiring guardrails via a `BedrockModel(guardrail_id=...)` constructor kwarg. That posture is **rejected** here — it is Strands-specific (per ADR-001 §Open Question 1 it was unverified in the v1.37.0 source) AND it diverges from the AWS Bedrock Runtime API's actual surface (which is call-time, not constructor-bound). The infra side (`infrastructure/governium-infra/...` per `infra-amendment-001-bedrock-guardrails.md` at infra commit `d63ece5`) wires `BEDROCK_GUARDRAIL_ID` env var into the Lambda; the backend side (this design) consumes it via call-time `guardrailConfig` injection on each `converse_stream` invocation. This aligns the two sides on a single call-time semantics.

Once wired, every `Agent.invoke(...)` call carries the guardrailConfig per request. The guardrail can:

- BLOCK the input (the user message hit a deny-list topic): the `BedrockModel.invoke(...)` returns a guardrail-blocked response indicator; no model call happens.
- BLOCK the output (the model's response hit a deny-list topic or PII pattern): the response is replaced with a guardrail-blocked indicator; the model's actual output is NOT returned.
- MASK content (PII detection): specific spans of input or output are replaced with masking tokens (e.g., `{NAME}`, `{EMAIL}`).
- PASS THROUGH unchanged.

This design specifies how the guardrail ID is plumbed into `BedrockModel`, how guardrail-blocked responses are surfaced to the user (Art.50 disclosure interaction), how guardrail interactions are recorded in the audit record (DEC-034 / DEC-039 interaction), how the `LLM_PROVIDER=anthropic` killswitch path handles the absence of guardrails (Anthropic API has no equivalent feature), and how the Phase 1 policy ID + version are managed.

## Decision

### Sub-decision A — Phase 1 scope

Phase 1 is a **DENY-only policy** scoped to a small set of obvious topic taxonomy items:

- Self-harm content (input or output)
- Hate speech / discriminatory content
- Sexual content
- Violence

These are AWS Bedrock Guardrails' standard "harmful categories" — a baseline safety layer. **Phase 1 does NOT include PII masking, custom topic deny-lists, prompt-injection filters, or tenant-administered policies.** Specifically and unambiguously:

- **PII masking is OUT OF SCOPE for Phase 1.** PII detection / scrubbing / mapping is fully owned by the application-layer pipeline:
  - **DEC-024** (TenantScopedPiiStore adapter pattern) — the per-tenant PII mapping store.
  - **DEC-059** (multilingual PII name scrub, Sonnet-based for Bulgarian) — the production-egress PII pipeline.
  - **design-003** (`PiiScrubbingSpanProcessor`) — the OTel observability-egress PII layer.
  - These three layers cover ingestion, query, retrieval, audit, and observability surfaces. Bedrock Guardrails PII filters would duplicate detection at a different layer with no coverage gap to fill in Phase 1. Phase 2 (operator-decided) may revisit this if a specific gap surfaces.
- **Custom topic deny-lists (banned-brand-token, etc.) are OUT OF SCOPE for Phase 1.** DEC-019 + DEC-031 + DEC-056 enforce the brand-regression wall at the agent-loop AND regression-wall levels; Bedrock Guardrails would duplicate.
- **Prompt-injection filters are OUT OF SCOPE for Phase 1.** DEC-050 trust-boundary XML wrapping is the primary defense; Bedrock Guardrails as a redundant net is a Phase 2 deliberation.
- **Tenant-administered policies are OUT OF SCOPE for Phase 1.** Phase 2+ territory.

Phase 1's value is "AWS-managed safety baseline as defense-in-depth." It does NOT replace the application-layer defenses; it is a redundant net for the four standard harmful categories only.

**Cross-doc alignment note (Pass-2 — post-Pass-1 audit S03 P1 reconciliation):** the infra-engineer's parallel fix commit on `d63ece5` aligns the infra-side Terraform Phase 1 policy to this DENY-only baseline (the prior draft of `infra-amendment-001-bedrock-guardrails.md` shipped EMAIL/PHONE/IP/CREDIT-DEBIT/PASSWORD/AWS-keys/EGN/CF/Steuer-ID PII filters; those are dropped in the infra fix per S03 reconciliation). After both fix commits land, backend and infra are aligned on "Phase 1 = the 4 standard harmful categories + nothing else; PII handled by DEC-024/DEC-059/design-003."

### Sub-decision B — Policy ID + version management

The Guardrails policy is provisioned by Terraform (infra-engineer territory) per the Sprint 2 infra amendments enumerated in S19's open items. The policy gets a stable identifier, e.g., `governium-{env}-guardrail-phase1`, with a Terraform-managed version.

The Lambda's environment variables include (Pass-2 update, post-Pass-1 audit F01 P1 — the env var carries the **bare guardrail ID** as accepted by the Bedrock Runtime API's `guardrailConfig.guardrailIdentifier` field, not the full ARN):

```
BEDROCK_GUARDRAIL_ID=<bare-guardrail-id>     # e.g., "abcd1234efgh"
BEDROCK_GUARDRAIL_VERSION=DRAFT               # or a numeric version after first publish
```

The infra-engineer's Terraform writes `module.bedrock_guardrail.guardrail_id` (which is the bare ID) into the Lambda env-var. The backend reads the bare ID and passes it to the call-time `guardrailConfig` field per request.

`config.py` exposes:

```
BEDROCK_GUARDRAIL_ID = os.environ.get("BEDROCK_GUARDRAIL_ID", "")
BEDROCK_GUARDRAIL_VERSION = os.environ.get("BEDROCK_GUARDRAIL_VERSION", "")
```

Empty strings (default) → no guardrail wired (see Sub-decision D for the audit-record three-state representation under this case — `guardrail_status: "not_wired"`). This is **fail-OPEN on guardrail wiring**: if the env vars are not set, `Agent.invoke(...)` calls do not pass `guardrailConfig` to the Bedrock Runtime API, and Bedrock runs without guardrails. Rationale: Guardrails are defense-in-depth, NOT primary defense. A Lambda that fails to deploy because env vars are missing would block the user-facing query path entirely; that is worse than running without guardrails for the duration of an incident.

(If a later Phase elevates Guardrails to PRIMARY defense — e.g., a regulator requirement to apply Guardrails on every call — the fail-open posture flips to fail-closed. Tracked in §Open questions.)

### Sub-decision C — Call-time `guardrailConfig` wiring (per-request, NOT constructor-bound)

**Pass-2 lock (post-Pass-1 audit F01 P1):** the guardrail is wired at call time, not constructor time. Each `Agent.invoke(...)` invocation passes a `guardrailConfig` dict to the underlying Bedrock Runtime `converse_stream` call. The factory in design-001 is unchanged from the no-guardrails baseline — `BedrockModel` is constructed without any `guardrail_*` kwargs. The per-request injection happens at the agent-loop level via Strands' documented call-builder extensibility (the implementation locus is the migrated `agent.py`'s `_get_agent_instance` per design-006 sub-decision D, which can build the Agent with a per-request `additional_model_request_fields` or equivalent kwarg, OR a custom Strands plugin hook that adds `guardrailConfig` to every `converse_stream` request body).

Pseudo-code at the agent-construction site (per request, inside `_get_agent_instance`):

```
def _get_agent_instance(data_source) -> Agent:
    # (per-request rebuild — see design-006 sub-decision D)
    model = build_strands_model()
    agent = Agent(
        model=model,
        tools=_load_decorated_tools(data_source),
        system_prompt=_load_system_prompt_yaml(),
    )
    if config.BEDROCK_GUARDRAIL_ID and config.BEDROCK_GUARDRAIL_VERSION:
        # Per-request guardrailConfig injection. Exact API surface verified
        # at design-006 implementation time against Strands v1.37.0 source.
        # If Strands exposes a plugin hook for converse-request augmentation,
        # use that. If not, fall back to a custom wrapper around BedrockModel
        # that injects guardrailConfig into the call kwargs of converse_stream.
        agent.set_request_hook(_inject_guardrail_config)
    return agent

def _inject_guardrail_config(request_kwargs: dict) -> dict:
    request_kwargs["guardrailConfig"] = {
        "guardrailIdentifier": config.BEDROCK_GUARDRAIL_ID,   # bare ID, not ARN
        "guardrailVersion": config.BEDROCK_GUARDRAIL_VERSION,
    }
    return request_kwargs
```

**Implementation note:** the exact hook surface in Strands v1.37.0 is verified at design-006 M6 implementation time. If Strands does not expose a request-augmentation hook, the fallback is a thin `BedrockModel` subclass that overrides the call-builder method to inject `guardrailConfig`. Either way, the contract is "every `converse_stream` invocation that this Agent makes carries the guardrailConfig per call."

Anthropic dormant path: NO guardrail wiring (Anthropic API has no equivalent affordance). Under killswitch-active mode, the Lambda runs without Guardrails. This is the second axis of "killswitch-active is a degraded posture" per design-002 §Sub-decision E — the operator accepts that Bedrock-incident-response trades some compliance posture for service availability.

### Sub-decision D — Guardrail-blocked response handling (user-facing)

When Bedrock Guardrails blocks an input or an output, the `BedrockModel.invoke(...)` returns a structured indicator (verify exact shape against v1.37.0 at implementation time; AWS Bedrock Runtime API returns a `stopReason` of `"guardrail_intervened"` plus an `actions` list). Strands surfaces this either as a custom exception or as a response object with a flag.

The migrated `agent.py` (design-006) catches the guardrail-blocked indicator and returns a **user-visible Art.50-disclosed response**:

```
"I cannot provide a response to this question. The content was flagged by an
automated safety filter. (AI-generated response per Art.50 EU AI Act, Bedrock
Claude Opus 4.6 with safety guardrails active.)"
```

Critical invariants:
- The Art.50 stamp is appended (DEC-039 per-provider model resolution still applies — `resolve_main_model()` returns the model that WOULD have been called).
- The audit record is built for the guardrail-blocked event (DEC-034 HMAC scope covers the response content; the guardrail-blocked content is the response). The `model_id` field carries the model that was prevented from running.
- The audit-record schema gets a new **three-state `guardrail_status` field** (Pass-2 update, post-Pass-1 audit S04 P2 — replaces the earlier two-state `guardrail_intervened` boolean which was ambiguous between "guardrails ran and found nothing" vs "guardrails were not wired"):

  | Value | Meaning |
  |---|---|
  | `"applied_no_intervention"` | `guardrailConfig` WAS attached to the request; the Bedrock response carries no `stopReason: "guardrail_intervened"` indicator. The guardrails ran and approved the content. |
  | `"applied_with_intervention"` | `guardrailConfig` WAS attached to the request; the Bedrock response carries `stopReason: "guardrail_intervened"` (or equivalent). Additional fields populated: `triggered_categories` (which Guardrails categories fired — self_harm / hate / sexual / violence / etc.) + `intervention_target` (`"input"` or `"output"`). |
  | `"not_wired"` | `BEDROCK_GUARDRAIL_ID` or `BEDROCK_GUARDRAIL_VERSION` env var was empty; no `guardrailConfig` was attached to the request. The Bedrock call ran without guardrails entirely. |

  Under `LLM_PROVIDER=anthropic` (killswitch-active), the field is `"not_wired"` (Anthropic has no equivalent affordance — sub-decision F).

  This three-state representation eliminates the prior two-state ambiguity: a regulator-facing audit can distinguish "guardrails applied and the content was clean" from "guardrails were not applied at all because the env var was empty."

  This requires an audit-record schema update — handled in design-006.

  Backward-compat: existing audit records without the field continue to verify under DEC-035 versioned key rotation (the field does not enter the HMAC scope; verifier reads `hmac_key_version` and computes HMAC over the same `content_hmac` scope regardless of new field presence). The verifier may treat a missing `guardrail_status` field as `"not_wired"` for record-display purposes.

### Sub-decision E — Guardrail interactions with DEC-050 trust-boundary wrapping

DEC-050 wraps 6 attacker-controlled fields from external search results in `<untrusted_external_source>` XML before passing to the model. Bedrock Guardrails operates at a different layer — it inspects the full prompt-text-to-Bedrock and the model's response. The two layers are complementary:

- DEC-050 strips and wraps known untrusted content (external-search results) before the prompt builds.
- Guardrails inspects the assembled prompt for attempted instruction injection patterns AND inspects the model's response for harmful output.

If both fire on the same conversation: DEC-050's wrapping is the primary mitigation (the model interprets wrapped content as DATA, not instructions). Guardrails is the redundant safety net. A response blocked by Guardrails on a wrapped-content attack indicates DEC-050's wrapping was insufficient against THIS specific payload — actionable signal worth surfacing to the audit record (sub-decision D).

### Sub-decision F — Killswitch interaction (DEC-038)

When `LLM_PROVIDER=anthropic`, the Lambda runs without guardrails (sub-decision C — `AnthropicModel` has no equivalent). The killswitch flip therefore degrades the safety posture as a known tradeoff. The Art.50 stamp under killswitch-active mode reflects the Anthropic model ID (per DEC-039); operators auditing a killswitch-active period can correlate the Art.50 stamp with the guardrail-disabled posture.

Operator playbook for a Bedrock-incident response:
1. Flip `LLM_PROVIDER=anthropic` (DEC-038's "phone-flippable" property).
2. Acknowledge: Guardrails are off. The safety posture is degraded for the duration.
3. Document the incident window for Art.5 / Art.32 reporting if it crosses a regulator-meaningful boundary.
4. Flip `LLM_PROVIDER=bedrock` when Bedrock recovery is confirmed.

### Sub-decision G — Guardrail-modified response handling (PII masking — Phase 2 territory but mechanism-locked here)

Guardrails can also MASK content (replace PII spans with masking tokens) instead of fully blocking. Phase 1 does not enable masking — but the SDK affordance handles it identically: the response object indicates which spans were masked and returns the masked content. The agent loop passes the masked content through to the user with the Art.50 stamp. Phase 2 enables PII masking when operator decides to wire it.

### Sub-decision H — Test invariants

Tests in `tests/test_strands_guardrails.py` (NEW) lock the design (Pass-2 update — call-time `guardrailConfig`, three-state `guardrail_status` audit field, Art.50 literal-text assertion, None-vs-False explicit assertion):

1. **Per-request guardrailConfig with env vars present:** invoke `Agent.invoke(...)` under `BEDROCK_GUARDRAIL_ID` + `BEDROCK_GUARDRAIL_VERSION` set; capture the `converse_stream` request body via mock; assert the body's top-level `guardrailConfig` field is `{"guardrailIdentifier": "<bare-id-from-env>", "guardrailVersion": "<version-from-env>"}`. (Pass-2: replaces the old "construction with guardrail kwargs" test — call-time semantics.)
2. **Per-request guardrailConfig absent when env vars empty:** invoke `Agent.invoke(...)` under both env vars set to empty string; assert the captured `converse_stream` request body has NO `guardrailConfig` field. The audit record for this invocation stamps `guardrail_status: "not_wired"`.
3. **Guardrail-blocked input handling:** mock the `BedrockModel.invoke(...)` to return the Bedrock response carrying `stopReason: "guardrail_intervened"`; assert the migrated `agent.py` surfaces the user-facing Art.50-stamped block message. (T02 P2: assert the response body contains the literal substring `"AI-generated"` AND the literal Bedrock model ID `"eu.anthropic.claude-opus-4-6-v1"` per DEC-037 AND the literal phrase `"safety filter"` (or whatever standardized phrasing design-006 sub-decision D's `_build_guardrail_blocked_response` lands on — locked at M6 implementation; the test asserts against a canonicalized phrase.) Three substring assertions, not one ambiguous one.)
4. **Audit record `guardrail_status: "applied_with_intervention"`:** under the guardrail-blocked path of test #3, assert the audit record's `guardrail_status` field equals the literal string `"applied_with_intervention"` (NOT `True`, NOT `"intervened"`, NOT a boolean; explicit string-equality check — T10 P3 None-vs-False discipline). Assert the `triggered_categories` field is a non-empty list. Assert the `intervention_target` field is one of the literal strings `"input"` or `"output"`. Assert the HMAC field still computes over `content_hmac` correctly per DEC-034 (HMAC scope unchanged).
5. **Audit record `guardrail_status: "applied_no_intervention"`:** under a normal Bedrock response with guardrails wired but no intervention, assert the audit record's `guardrail_status` field equals the literal string `"applied_no_intervention"`. Assert `triggered_categories` and `intervention_target` are absent / `None` (NOT empty list, NOT False — T10 P3 None-vs-False; the absence of intervention means the keys do not appear in the record).
6. **Killswitch-active path (Anthropic, no guardrails):** mock `LLM_PROVIDER=anthropic`; invoke; assert the audit record's `guardrail_status` field equals the literal string `"not_wired"` (NOT `None`, NOT `False`, NOT absent — the field is meaningful and explicit-stringly-stamped under Anthropic mode to distinguish "Anthropic mode where guardrails do not apply" from "Bedrock mode where the env var was empty," with both rendering as `"not_wired"` per the schema's design intent).
7. **Backward-compat with old audit records:** load a pre-Phase-1 audit record (without the `guardrail_status` field); the verifier MUST validate the HMAC under DEC-035 `v1` key successfully. The display layer (or verifier output) MAY treat the missing field as `"not_wired"` for rendering purposes, but the HMAC verification path is strictly unchanged.

## Consequences

**Positive:**
- AWS-managed content-safety baseline applied to every Bedrock call.
- Defense-in-depth: complements DEC-050 trust-boundary wrapping at a different layer.
- First-class SDK affordance: no custom Bedrock client wrapping required.
- Audit-record visibility: regulators auditing a guardrail-blocked event can see the categories that fired.
- Phase 2 path (masking, custom topics, tenant-administered) is mechanism-already-wired.

**Negative:**
- Latency: Guardrails inspection adds Bedrock-side latency per call (AWS publishes ~50–200 ms typical for the 4-category Phase 1 baseline). Acceptable; tracked.
- Cost: Guardrails is billed separately by AWS per evaluation. Rough order-of-magnitude: cents per thousand evaluations. Tracked in cost monitoring.
- False-positive risk: a Guardrails category fires on legitimate contract content (e.g., a contract clause discussing a workplace-injury indemnity might trip "violence" deny). Mitigation: monitor blocked-rate; tune in Phase 2.
- Killswitch-active mode degrades safety posture (sub-decision F). Documented; operator-accepted tradeoff.
- Audit-record schema change: adding the three-state `guardrail_status` field (per sub-decision D) requires migration / forward-compat consideration. Handled in design-006.
- Strands `BedrockModel(guardrail_id=...)` API surface assumed; verify at implementation time. If the affordance is not present in v1.37.0, fall back to a custom `BedrockModel` subclass that overrides `invoke()` to pass `guardrailIdentifier` to `bedrock-runtime`. Tracked in §Open questions.

**Invariants preserved:**
- DEC-034 HMAC audit trail: scope unchanged (covers `content_hmac` field).
- DEC-035 versioned HMAC key rotation: unchanged.
- DEC-038 `LLM_PROVIDER` killswitch: preserved; killswitch-active mode trades guardrails for availability (documented).
- DEC-039 per-provider model ID resolution: preserved; the model_id stamp on a guardrail-blocked audit record reflects the model that WOULD have run.
- DEC-050 trust-boundary wrapping: preserved (sub-decision E); guardrails are complementary not replacement.
- Art.50 disclosure surface: preserved and enriched with safety-filter language on guardrail-blocked responses.

**Invariants weakened:** none. The killswitch-active no-guardrails posture is a known degradation but not a DEC weakening — DEC-038 already specifies "Anthropic dormant path is the killswitch fallback" without a guardrails parity claim.

## Alternatives considered

### Apply Guardrails at the WAF layer

What it is: configure CloudFront / API Gateway WAF with content-pattern rules instead of relying on Bedrock Guardrails.

Why rejected: WAF rules operate on raw HTTP request content, not on the LLM response. Guardrails operates AT the model boundary, where content has been semantically processed. Different layer; different threat model. Both are valuable; this design ships Guardrails because it is the load-bearing AI-safety boundary. WAF is already in place per `state/INFRA_STATE.md`.

### Tenant-administered Guardrails policies

What it is: each tenant configures their own Guardrails policy via a tenant-config UI; the Lambda reads the tenant's policy ID at request time.

Why rejected for Phase 1: tenant-administration is a Phase 2+ capability. Phase 1 ships a single central policy. Mechanism is not blocked by Phase 1's design — the call-time `guardrailConfig` injection (sub-decision C) already supports per-request policy selection. Phase 2 extends `_inject_guardrail_config` to read the per-tenant policy ID from DynamoDB or tenant config at request time.

### Guardrails always enabled (fail-closed if env vars unset)

What it is: `build_strands_model()` raises if `BEDROCK_GUARDRAIL_ID` is not set.

Why considered then rejected: would block all queries during any Terraform misconfiguration of the Guardrails resource. Phase 1's value-vs-availability calibration is "Guardrails are defense-in-depth; an unwired guardrail is an operational degradation, not a correctness regression." Fail-open is correct for Phase 1. Re-evaluate at Phase 2 if the regulator requires guarantees.

### Custom topic deny-list including banned-brand tokens

What it is: extend the Guardrails policy beyond AWS's standard categories with a Governium-specific topic deny-list covering the banned-brand surface.

Why rejected for Phase 1: DEC-019 (zero-search keyword block) + DEC-031 (regression wall scope) + DEC-056 (branded-project regression wall consolidation) already enforce these at the application layer. Duplicating into Guardrails is operational overhead for marginal defense-in-depth value. Phase 2 may revisit if the application-layer defenses prove insufficient (which would itself be a P0 finding).

## Open questions

1. **Strands per-request guardrailConfig hook surface in v1.37.0.** Verify the actual call-builder extensibility surface against source at design-006 M6 implementation time. The candidates are: (a) a request-augmentation plugin / hook (preferred — clean separation), (b) `Agent.invoke()` accepting a `guardrailConfig` kwarg and threading it down (less likely given Strands' Model abstraction), (c) a `BedrockModel` subclass overriding the call-builder method to inject `guardrailConfig` into `converse_stream` request kwargs (always-available fallback). Whichever surface is used, the contract is "every `converse_stream` invocation carries `guardrailConfig` per call when env vars are set." Operator-judged at M6 implementation; the per-request semantics are locked, only the SDK affordance choice is open.

2. **Guardrails policy authoring.** The actual content of the Phase 1 policy (DENY thresholds for each category) is operator-authored. Recommendation: use AWS Bedrock Guardrails console's default-recommended settings for the 4 standard categories; review CloudWatch logs after first week of use for false-positive patterns; tune.

3. **Audit-record schema migration.** Adding the three-state `guardrail_status` field (per sub-decision D) requires backward-compat for existing records (without the field). DEC-035 versioned key rotation supports this naturally — old records have HMAC under `v1` and no `guardrail_status` field; new records have HMAC under `v1` and the new field. Verifier reads `hmac_key_version` and computes HMAC over the same `content_hmac` scope regardless of new field presence. No HMAC scope change required. Verifier may treat missing field as `"not_wired"` for display purposes only; HMAC verification path strictly unchanged. Confirmed acceptable; tracked for design-006 implementation.

4. **Phase 2 mechanism for PII masking.** The masking response shape from Bedrock Guardrails returns spans that were masked. Surfacing these to the user requires deciding: do we restore the original content (defeats the masking), keep the masked content (user sees `{NAME}` placeholders), or render a different message? Phase 2 territory; not blocking for Phase 1.

5. **Cost monitoring.** Guardrails per-evaluation pricing should land in a CloudWatch metric / dashboard. Infra-engineer territory; tracked alongside the Phase 1 Terraform amendment.

6. **Phase 1 → Phase 2 transition.** When Phase 2 enables PII masking and tenant-administered policies, the design here may need amendment. Flagged for sprint-boundary review.

## Test plan

> Per `.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" expectations. Sub-decision H enumerates the test invariants in detail; this section consolidates them into the categories required by orchestration discipline.

### 1. Unit test category

- **`tests/test_strands_guardrails.py`** (NEW, M6 commit) — lower bound ≥ 7 tests per design-006 sub-decision F:
  - **Test 1:** Per-request `guardrailConfig` injection with env vars present (sub-decision H#1) — assert request body's top-level `guardrailConfig` field is `{"guardrailIdentifier": <bare-id>, "guardrailVersion": <version>}`.
  - **Test 2:** Per-request `guardrailConfig` absent when env vars empty (sub-decision H#2) — assert no `guardrailConfig` in request body; audit record stamps `guardrail_status: "not_wired"`.
  - **Test 3:** Guardrail-blocked input handling (sub-decision H#3) — Art.50 literal-text assertion: response body contains `"AI-generated"`, the Bedrock model ID `"eu.anthropic.claude-opus-4-6-v1"`, and `"safety filter"` substrings.
  - **Test 4:** Audit record `"applied_with_intervention"` (sub-decision H#4) — explicit string equality on `guardrail_status`; non-empty `triggered_categories` list; literal `"input"` or `"output"` `intervention_target`; HMAC scope unchanged.
  - **Test 5:** Audit record `"applied_no_intervention"` (sub-decision H#5) — explicit string equality; `triggered_categories` and `intervention_target` ABSENT (None-vs-False discipline).
  - **Test 6:** Killswitch-active path (sub-decision H#6) — `LLM_PROVIDER=anthropic`; audit record stamps `"not_wired"` literal string.
  - **Test 7:** Backward-compat with old audit records (sub-decision H#7) — verifier validates pre-Phase-1 records under DEC-035 `v1` key.

### 2. Integration test category

- M6 end-to-end smoke (operator-driven, Sprint 2 W2 deliverable): after M6 lands and the Terraform Guardrails resource is provisioned in dev, the operator invokes the handler with a deliberate-trigger payload (e.g., a self-harm-related query) and confirms (a) the response is the Art.50-stamped block message, (b) the audit record DynamoDB row stamps `guardrail_status: "applied_with_intervention"`, (c) CloudWatch logs the guardrail-block event.
- M6 ↔ design-003 integration: a guardrail-blocked invocation MUST also pass through the PII span scrubber. Test the composition: a span emitted during a guardrail-blocked call has the same redaction posture as a non-blocked call.

### 3. Regression test (catches drift / future weakening)

- **Call-time semantics lock-in:** if a future refactor accidentally moves guardrail wiring from per-request `guardrailConfig` to a `BedrockModel(guardrail_id=...)` constructor kwarg (the rejected pre-Pass-2 posture), test #1 fails because the captured request body assertion explicitly looks for the field at the request top-level, not in constructor kwargs.
- **Bare-ID lock-in:** test #1 asserts the env var value is the bare ID literal, not an ARN. A future refactor that switches the env-var format to ARN fails the assertion.
- **Three-state audit field lock-in:** tests #4–#6 assert literal string equality on `guardrail_status`. A regression that re-introduces a two-state boolean (the rejected pre-Pass-2 posture) fails the literal-string assertion.
- **Phase-1 scope lock-in:** the Terraform-side Phase-1 policy (infra-engineer territory) limits the policy to the 4 standard harmful categories. A future infra commit that adds PII filters back into Phase 1 (re-introducing the divergence Pass-1 audit S03 surfaced) is caught by the regulator-facing review at next phase boundary.

### 4. Negative test (failure mode)

- Test #2 (env vars empty) is the explicit fail-OPEN-on-wiring negative test — no `guardrailConfig`, audit record stamps `"not_wired"`.
- Test #6 (killswitch-active) is the second negative path — Anthropic mode has no equivalent affordance; audit record stamps `"not_wired"`.
- A test that mocks `BedrockModel.invoke(...)` to raise an unexpected exception (NOT a guardrail-blocked indicator) MUST surface a fail-closed audit-record path with `model_id` reflecting the model that WOULD have run, NOT a fallback to Anthropic.

### 5. Phase-boundary game-day assertion

- Sprint 2 close: M6 has landed. The Terraform Guardrails resource is provisioned in dev (infra-engineer territory). Operator-driven smoke confirms the block message + audit-record three-state field round-trip.
- A regulator-facing review (operator-judged) confirms the Phase-1 policy scope is exactly the 4 standard harmful categories — no PII filters, no custom topic deny-lists, no prompt-injection filters. Locks the cross-doc alignment with design-003 + DEC-024 + DEC-059.
- The killswitch-active mode's degraded posture (no guardrails under Anthropic) is documented in the runbook and confirmed by sub-decision F's operator playbook.
- Cost monitoring (Open Question 5) has produced at least one CloudWatch metric data-point for guardrails per-evaluation cost; tracked in the cost dashboard.

## References

- **DEC-034** (`state/DECISIONS_APPEND.md` lines 159–170): keyed HMAC audit trail. HMAC scope unchanged by this design.
- **DEC-035** (`state/DECISIONS_APPEND.md` lines 174–186): versioned HMAC key rotation. Forward-compat for the new three-state `guardrail_status` field (per sub-decision D).
- **DEC-038** (`state/DECISIONS_APPEND.md` lines 221–233): `LLM_PROVIDER` killswitch. Killswitch-active mode runs without guardrails (sub-decision F).
- **DEC-039** (`state/DECISIONS_APPEND.md` lines 237–248): per-provider model ID resolution. Preserved for guardrail-blocked audit records.
- **DEC-050** (`state/DECISIONS_APPEND.md` lines 428–447): trust-boundary XML wrapping. Complementary at a different layer (sub-decision E).
- **ADR-001** (`adr-001-strands-adoption.md`): parent ADR; this design implements Phase 1 of S18 WU-17 decision A.
- **`design-001-bedrock-model-killswitch.md`**: factory function this design extends with guardrail kwargs.
- **`design-003-pii-span-scrubbing.md`**: PII span scrubber that runs on guardrail-blocked spans too (the spans still emit; the scrubber still redacts).
- **`design-006-agent-py-migration.md`**: implementation locus for guardrail-blocked response handling + audit-record schema update.
- **AWS Bedrock Guardrails**: https://docs.aws.amazon.com/bedrock/latest/userguide/guardrails.html (verify API surface at implementation time).
- **Sprint 2 plan** (`docs/beta-definition-and-ship-plan.md` + S18 WU-17 carry-forward in `state/sessions/2026-04-26-session18.md` and `state/sessions/2026-05-03-session19.md`).
