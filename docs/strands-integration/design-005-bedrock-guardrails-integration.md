# Design-005 — Bedrock Guardrails integration via Strands `BedrockModel(guardrail_id=...)` (Phase 1)

**Status:** DRAFT
**Authors:** backend-engineer (drafted 2026-05-03, S19)
**Sprint:** Sprint 2 W1
**Lens calibration:** **3-lens** (correctness + security + test-quality). Security sub-carve-out (`.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" sub-carve-out item d — authentication/authorization flow + safety boundary). Bedrock Guardrails are a content-safety boundary AND a regulator-facing artifact; a misconfigured Guardrails policy weakens the Art.50 disclosure surface (DEC-039) and the trust-boundary wrapping invariant (DEC-050). The implementation locus is also where killswitch wiring (DEC-038) intersects with guardrail-blocked response handling.

---

## Context

S18 WU-17 decision A (per `state/sessions/2026-04-26-session18.md` and the carry-forward in `state/sessions/2026-05-03-session19.md`) commits to shipping Bedrock Guardrails Phase 1 in Sprint 2 W1. Bedrock Guardrails (`aws_bedrock_guardrail` Terraform resource) is AWS's content-safety policy framework: tenant-administered or central-administered topic deny-lists, sensitive-data redaction patterns, profanity filters, prompt-injection heuristics, etc. The policy is identified by a Guardrail ID + version pair, and it is applied per-Bedrock-call by passing the IDs to the Bedrock Runtime API.

In the pre-Strands code path, applying a guardrail to `boto3.client("bedrock-runtime").invoke_model(...)` requires passing `guardrailIdentifier` and `guardrailVersion` kwargs (or equivalent — verify against current boto3 signature). That has not been wired in the existing `llm_client._invoke_bedrock()`.

Under Strands, `BedrockModel` accepts `guardrail_id` and `guardrail_version` as constructor args (verify against v1.37.0 source at implementation time — this design assumes the affordance per ADR-001's framing of "Bedrock Guardrails integrates as a first-class SDK affordance"). Once bound, every `Agent.invoke(...)` call routes through the guardrail. The guardrail can:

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

These are AWS Bedrock Guardrails' standard "harmful categories" — a baseline safety layer. **Phase 1 does NOT include:**
- Custom topic deny-lists (e.g., banned-brand-token deny-lists — DEC-019 + DEC-031 + DEC-056 already enforce these at the agent-loop and regression-wall levels)
- PII masking (DEC-024 / DEC-059 / design-003 cover PII at the application + observability layers)
- Prompt-injection filters (DEC-050 trust-boundary wrapping is the primary defense at the application layer)
- Tenant-administered policies (operator territory; deferred to Phase 2 or later)

Phase 1's value is "AWS-managed safety baseline as defense-in-depth." It does not replace the application-layer defenses; it is a redundant net.

### Sub-decision B — Policy ID + version management

The Guardrails policy is provisioned by Terraform (infra-engineer territory) per the Sprint 2 infra amendments enumerated in S19's open items. The policy gets a stable identifier, e.g., `governium-{env}-guardrail-phase1`, with a Terraform-managed version.

The Lambda's environment variables include:

```
BEDROCK_GUARDRAIL_ID=arn:aws:bedrock:eu-central-1:<acct>:guardrail/<id>
BEDROCK_GUARDRAIL_VERSION=DRAFT      # or a numeric version after first publish
```

`config.py` exposes:

```
BEDROCK_GUARDRAIL_ID = os.environ.get("BEDROCK_GUARDRAIL_ID", "")
BEDROCK_GUARDRAIL_VERSION = os.environ.get("BEDROCK_GUARDRAIL_VERSION", "")
```

Empty strings (default) → no guardrail wired. This is **fail-OPEN on guardrail wiring**: if the env vars are not set, `BedrockModel` is constructed without `guardrail_id`/`guardrail_version`, and Bedrock Runtime calls run without guardrails. Rationale: Guardrails are defense-in-depth, NOT primary defense. A Lambda that fails to deploy because env vars are missing would block the user-facing query path entirely; that is worse than running without guardrails for the duration of an incident.

(If a later Phase elevates Guardrails to PRIMARY defense — e.g., a regulator requirement to apply Guardrails on every call — the fail-open posture flips to fail-closed. Tracked in §Open questions.)

### Sub-decision C — `BedrockModel` constructor wiring

The factory (per design-001) plumbs the env vars into `BedrockModel`:

```
def build_strands_model() -> Model:
    if config.LLM_PROVIDER == "bedrock":
        bedrock_kwargs = {
            "model_id": config.MAIN_MODEL,
            "region_name": "eu-central-1",
        }
        if config.BEDROCK_GUARDRAIL_ID and config.BEDROCK_GUARDRAIL_VERSION:
            bedrock_kwargs["guardrail_id"] = config.BEDROCK_GUARDRAIL_ID
            bedrock_kwargs["guardrail_version"] = config.BEDROCK_GUARDRAIL_VERSION
        return BedrockModel(**bedrock_kwargs)
    elif config.LLM_PROVIDER == "anthropic":
        return AnthropicModel(api_key=..., model=...)
    ...
```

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
- A dedicated `guardrail_intervened` flag is added to the audit record schema, with:
  - `triggered_categories`: which Guardrails categories fired (self_harm / hate / sexual / violence / etc.)
  - `intervention_target`: `"input"` or `"output"` (which side was blocked)
  This requires an audit-record schema update — handled in design-006.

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

Tests in `tests/test_strands_guardrails.py` (NEW) lock the design:

1. **Construction with guardrail env vars present:** `build_strands_model()` returns `BedrockModel` with `guardrail_id` + `guardrail_version` set.
2. **Construction with guardrail env vars absent:** `build_strands_model()` returns `BedrockModel` WITHOUT `guardrail_id` / `guardrail_version` kwargs.
3. **Construction under `LLM_PROVIDER=anthropic`:** returns `AnthropicModel` with no guardrail-related kwargs (n/a for the Anthropic SDK).
4. **Guardrail-blocked input handling:** mock the `BedrockModel` to raise/return a guardrail-blocked indicator on invoke; assert the migrated `agent.py` surfaces the user-facing Art.50-stamped block message.
5. **Audit record `guardrail_intervened` flag:** assert the audit record produced under a guardrail-blocked path has the new field populated; assert the HMAC field still computes over `content_hmac` correctly per DEC-034.
6. **Killswitch-active path (no guardrails):** mock `LLM_PROVIDER=anthropic`; invoke; assert the audit record's `guardrail_intervened` field is absent or `null` (not False — the field is meaningful only when guardrails were wired).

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
- Audit-record schema change: adding `guardrail_intervened` field requires migration / forward-compat consideration. Handled in design-006.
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

Why rejected for Phase 1: tenant-administration is a Phase 2+ capability. Phase 1 ships a single central policy. Mechanism is not blocked by Phase 1's design (we can extend `BedrockModel(guardrail_id=...)` to be per-request rather than per-construction by switching to `bedrock-runtime`'s call-time guardrail kwargs in Phase 2).

### Guardrails always enabled (fail-closed if env vars unset)

What it is: `build_strands_model()` raises if `BEDROCK_GUARDRAIL_ID` is not set.

Why considered then rejected: would block all queries during any Terraform misconfiguration of the Guardrails resource. Phase 1's value-vs-availability calibration is "Guardrails are defense-in-depth; an unwired guardrail is an operational degradation, not a correctness regression." Fail-open is correct for Phase 1. Re-evaluate at Phase 2 if the regulator requires guarantees.

### Custom topic deny-list including banned-brand tokens

What it is: extend the Guardrails policy beyond AWS's standard categories with a Governium-specific topic deny-list covering the banned-brand surface.

Why rejected for Phase 1: DEC-019 (zero-search keyword block) + DEC-031 (regression wall scope) + DEC-056 (branded-project regression wall consolidation) already enforce these at the application layer. Duplicating into Guardrails is operational overhead for marginal defense-in-depth value. Phase 2 may revisit if the application-layer defenses prove insufficient (which would itself be a P0 finding).

## Open questions

1. **`BedrockModel(guardrail_id=...)` API in v1.37.0.** Verify against source at design-006 implementation time. If not present (or named differently), fallback patterns:
   - Subclass `BedrockModel`, override `_invoke_bedrock_call()` (or whatever the SDK names it) to pass `guardrailIdentifier`/`guardrailVersion` to `bedrock-runtime.invoke_model()` via the underlying boto3 client.
   - Or wait for Strands to add the affordance (deferring Phase 1 to W2 or W3).
   - Operator decision when the gap is confirmed.

2. **Guardrails policy authoring.** The actual content of the Phase 1 policy (DENY thresholds for each category) is operator-authored. Recommendation: use AWS Bedrock Guardrails console's default-recommended settings for the 4 standard categories; review CloudWatch logs after first week of use for false-positive patterns; tune.

3. **Audit-record schema migration.** Adding `guardrail_intervened` field requires backward-compat for existing records (without the field). DEC-035 versioned key rotation supports this naturally — old records have HMAC under `v1` and no `guardrail_intervened` field; new records have HMAC under `v1` and the new field. Verifier reads `hmac_key_version` and computes HMAC over the same `content_hmac` scope regardless of new field presence. No HMAC scope change required. Confirmed acceptable; tracked for design-006 implementation.

4. **Phase 2 mechanism for PII masking.** The masking response shape from Bedrock Guardrails returns spans that were masked. Surfacing these to the user requires deciding: do we restore the original content (defeats the masking), keep the masked content (user sees `{NAME}` placeholders), or render a different message? Phase 2 territory; not blocking for Phase 1.

5. **Cost monitoring.** Guardrails per-evaluation pricing should land in a CloudWatch metric / dashboard. Infra-engineer territory; tracked alongside the Phase 1 Terraform amendment.

6. **Phase 1 → Phase 2 transition.** When Phase 2 enables PII masking and tenant-administered policies, the design here may need amendment. Flagged for sprint-boundary review.

## References

- **DEC-034** (`state/DECISIONS_APPEND.md` lines 159–170): keyed HMAC audit trail. HMAC scope unchanged by this design.
- **DEC-035** (`state/DECISIONS_APPEND.md` lines 174–186): versioned HMAC key rotation. Forward-compat for the new `guardrail_intervened` field.
- **DEC-038** (`state/DECISIONS_APPEND.md` lines 221–233): `LLM_PROVIDER` killswitch. Killswitch-active mode runs without guardrails (sub-decision F).
- **DEC-039** (`state/DECISIONS_APPEND.md` lines 237–248): per-provider model ID resolution. Preserved for guardrail-blocked audit records.
- **DEC-050** (`state/DECISIONS_APPEND.md` lines 428–447): trust-boundary XML wrapping. Complementary at a different layer (sub-decision E).
- **ADR-001** (`adr-001-strands-adoption.md`): parent ADR; this design implements Phase 1 of S18 WU-17 decision A.
- **`design-001-bedrock-model-killswitch.md`**: factory function this design extends with guardrail kwargs.
- **`design-003-pii-span-scrubbing.md`**: PII span scrubber that runs on guardrail-blocked spans too (the spans still emit; the scrubber still redacts).
- **`design-006-agent-py-migration.md`**: implementation locus for guardrail-blocked response handling + audit-record schema update.
- **AWS Bedrock Guardrails**: https://docs.aws.amazon.com/bedrock/latest/userguide/guardrails.html (verify API surface at implementation time).
- **Sprint 2 plan** (`docs/beta-definition-and-ship-plan.md` + S18 WU-17 carry-forward in `state/sessions/2026-04-26-session18.md` and `state/sessions/2026-05-03-session19.md`).
