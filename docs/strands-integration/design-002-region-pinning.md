# Design-002 — Explicit `region_name="eu-central-1"` plumbing through Strands `BedrockModel`

**Status:** DRAFT
**Authors:** backend-engineer (drafted 2026-05-03, S19)
**Sprint:** Sprint 2 W1
**Lens calibration:** **1-lens** (correctness only). This is a regional-pinning correctness invariant. No new cryptographic primitive, no new IAM scoping, no new auth flow, no new PII pipeline shape, no new tenant-isolation boundary primitive — DEC-037's existing Schrems II / GDPR Art.44–46 invariant is preserved verbatim, this design only specifies how it gets threaded through the new Strands `BedrockModel` constructor. The security-load-bearing primitive (the EU cross-region inference profile model IDs) was authored at DEC-037 and is unchanged here.

---

## Context

DEC-037 (`state/DECISIONS_APPEND.md` lines 205–217) specifies the EU cross-region inference profiles for Bedrock:

- `MAIN_MODEL = "eu.anthropic.claude-opus-4-6-v1"` (with `-v1` suffix)
- `CLASSIFIER_MODEL = "eu.anthropic.claude-sonnet-4-6"` (no `-v1` suffix — intentional per AWS docs)

The `eu.` prefix is what makes both Schrems II compliant: when invoked from `eu-central-1`, the inference profile routes to one of 6 EU destination regions only. Without the prefix, no inference profile; the request falls back to Bedrock on-demand which may not be available in `eu-central-1` for the specific model ID.

The old `llm_client._invoke_bedrock()` constructs the `boto3` Bedrock Runtime client with `region_name="eu-central-1"` explicit:

```
session = boto3.session.Session()
client = session.client("bedrock-runtime", region_name="eu-central-1")
```

Under Strands, `BedrockModel.__init__` constructs its own `boto3` Bedrock Runtime client. The constructor accepts a `region_name` kwarg. If omitted, the SDK falls through to the default boto3 region resolution chain:

1. `region_name` kwarg (explicit)
2. `AWS_REGION` env var
3. `AWS_DEFAULT_REGION` env var
4. `~/.aws/config` profile region
5. EC2 / ECS / Lambda metadata region (the runtime's deployment region)

On a Lambda deployed to `eu-central-1`, step 5 will resolve to `eu-central-1` and the request will route correctly. **But the resolution is fragile.** A developer running tests on a workstation with `AWS_REGION=us-east-1` set would silently route to `us-east-1` if the kwarg is omitted. A misconfigured Terraform deployment to a non-EU region would silently fall through to that region. The fail mode is "Bedrock returns an error because the inference profile is unknown in that region" — not "the request silently routes to the US." But error-on-misconfigure is still strictly worse than fail-closed-on-misconfigure when the operator's mental model is "we always pin region explicitly."

ADR-001's caveat 1 mandates: `BedrockModel` MUST be constructed with `region_name="eu-central-1"` (literal string). This design doc specifies the literal-string requirement, the rejection of env-var-based resolution, the fail-mode if region is misconfigured, and the test that locks it.

## Decision

### Sub-decision A — Literal string, not env-var

The `region_name` kwarg passed to `BedrockModel(...)` is the literal string `"eu-central-1"`, not `os.environ.get("AWS_REGION")`, not `config.AWS_REGION`, not any indirection.

```
BedrockModel(
    model_id=config.MAIN_MODEL,
    region_name="eu-central-1",   # literal — DEC-037 + ADR-001 caveat 1
    ...
)
```

Rationale: a literal string is grep-able. A regulator (or a future engineer auditing for Schrems II compliance) can run `grep -rn 'region_name=' claude_architect_lab/contract_agent/` and visually confirm every Bedrock construction site is pinned to `eu-central-1`. An env-var-based resolution requires reasoning about deployment configuration to make the same claim.

### Sub-decision B — Single source of truth for the pinning

The `BedrockModel` is constructed in `contract_agent/llm_client.py::build_strands_model()` (per design-001). That is the single call site. Every other Strands `Agent` construction in production code paths through this factory.

Tests that need a different region (none currently anticipated, but if a future test mocks Bedrock against a localstack on a different port) MUST either (a) monkey-patch the factory directly with explicit justification, or (b) construct `BedrockModel` outside the factory with a code comment citing this design doc.

### Sub-decision C — Fail-mode if region misconfigured

The literal-string pinning leaves no room for a "wrong region" misconfiguration AT THE BEDROCKMODEL CONSTRUCTION SITE. However, a deeper misconfiguration class still exists: a Lambda deployed to a non-eu region (a hypothetical mistake) would be `boto3`-aware of `eu-central-1` (the literal string) but would invoke cross-region — i.e., the `eu-central-1` Bedrock endpoint from a non-eu Lambda execution environment. This is technically allowed by AWS (cross-region API calls are routine) but it routes the request through cross-region networking that may not pass the same Schrems II analysis.

**Mitigation (orthogonal — infra-engineer territory; Pass-2 P3 F07 — explicit Terraform reference):** the Lambda deployment is locked to `eu-central-1` per ADR #15 and `state/INFRA_STATE.md`. The Terraform `aws_lambda_function` resources in `infrastructure/governium-infra/modules/lambda/main.tf` (the `aws_lambda_function` resource block) are deployed under the `eu-central-1` provider context configured at `infrastructure/governium-infra/environments/dev/providers.tf` (or its production equivalent in `environments/prod/`). The provider-region pinning is what guarantees that `terraform apply` cannot accidentally deploy the Lambda to a non-EU region — Terraform fails the apply if the region in the resource arguments diverges from the provider's region. A test against this would be: `aws lambda get-function --function-name governium-{env}-query-handler --region eu-central-1` returns success; the same call with `--region us-east-1` returns 404. This is infra-engineer territory; this design doc only flags the dependency.

**Mitigation (in-scope — backend test):** a unit test in `tests/test_strands_region_pinning.py` (NEW; specified by design-006) constructs the factory and asserts:
- `Agent.model.region_name == "eu-central-1"` (or whatever attribute the SDK exposes for the bound region — verify against v1.37.0 source)
- The grep regression: `grep -rn 'BedrockModel(' contract_agent/` returns matches that all include `region_name="eu-central-1"` literal.

The grep test is the durable invariant. If a future refactor adds a second `BedrockModel` construction site without the literal-string pin, the test fails.

### Sub-decision D — `CLASSIFIER_MODEL` (Sonnet) construction

Bedrock-side classifier calls (DEC-062 multilingual case-law classification, DEC-059 Sonnet PII scrub for Bulgarian names) currently use a separate `boto3` client construction OR re-use the same `_invoke_bedrock()` helper. Under the migrated path, these calls may move to a separate `Model` instance (e.g., a dedicated `BedrockModel(model_id=config.CLASSIFIER_MODEL, region_name="eu-central-1", ...)`) for the classifier-only paths.

Same pinning rule applies: every `BedrockModel(model_id=config.CLASSIFIER_MODEL, ...)` construction MUST also pass `region_name="eu-central-1"`. The factory in design-001 may grow a second function `build_classifier_model()` or accept a `model_id` argument. Specifics: design-006.

### Sub-decision E — Region pinning for the dormant Anthropic path

The `AnthropicModel(api_key=..., model=...)` constructor does not take a region_name (Anthropic API is a single global endpoint). DEC-037 EU residency does NOT apply to the Anthropic dormant path — that path is the killswitch fallback under DEC-038, and a regional incident IS the trigger for using it. If a tenant flips to `LLM_PROVIDER=anthropic` due to a Bedrock incident, the Anthropic call routes to Anthropic's global endpoint (US-hosted under their default architecture). This is a known degradation of the data-residency posture during a killswitch-active incident, NOT a regression of DEC-037 (which only covers the Bedrock path). The Art.50 disclosure stamp (per DEC-039) reflects the Anthropic model ID under killswitch-active mode, providing tenant-visible evidence that the routing has changed.

(If a tenant has SCC-incompatible data residency requirements that prohibit even a transient Anthropic fallback, that tenant must NOT have the killswitch flipped. This is operator-territory mitigation, not a code-level constraint.)

**Pass-2 candidate-DEC pointer (post-Pass-1 audit S08 P3):** at Beta-pilot-live phase transition, an SCC-aware per-tenant killswitch routing decision becomes load-bearing. Today the killswitch is a global Lambda-environment-variable flip — every tenant on the Lambda is routed to whichever provider is selected. A SCC-incompatible tenant that loaded onto a Lambda in killswitch-active mode would trigger an Art.44–46 violation. The candidate decision (filed at next claude.ai web round-trip; flagged here so the gap is on-record):

> **DEC-XXX candidate (SCC-aware tenant routing under killswitch-active mode):** when `LLM_PROVIDER=anthropic` is flipped, the Lambda must consult per-tenant SCC-compatibility flags (stored in DynamoDB tenant-config table) before processing the request. SCC-incompatible tenants either (a) receive a service-unavailable response with operator-defined messaging, OR (b) are routed to a separate eu-central-1-only Lambda that lacks the killswitch flip. The choice between (a) and (b) is operator-judged at DEC-filing time.

This candidate-DEC's filing is gated on Beta-pilot-live phase transition + the first SCC-incompatible tenant being onboarded. Not load-bearing for pre-beta exploration with synthetic tenants.

## Consequences

**Positive:**
- DEC-037's Schrems II / GDPR Art.44–46 invariant is preserved and grep-auditable.
- A regulator audit can confirm region pinning by reading `grep -rn 'region_name=' claude_architect_lab/contract_agent/`.
- Future development cannot accidentally introduce a non-eu Bedrock construction site without the regression test failing.

**Negative:**
- A literal string is harder to override for legitimate dev / test scenarios (e.g., running tests against a localstack mock on a different region). Mitigation: tests that need an alternate region monkey-patch the factory with explicit justification.
- Minor code-aesthetic cost: a second `BedrockModel` construction site (design-006 may surface several across the migrated codebase) means the literal `"eu-central-1"` appears N times. The tradeoff is the grep-auditability property.

**Invariants preserved (verbatim):**
- DEC-037 EU cross-region inference profiles — Schrems II / GDPR Art.44–46. Locked at the `BedrockModel` constructor surface (sub-decision A).
- DEC-038 killswitch — the Anthropic dormant path operates outside DEC-037's scope; this is documented but unchanged (sub-decision E).
- DEC-039 per-provider model ID resolution — orthogonal; lives in `resolve_main_model()`.

**Invariants weakened:** none.

## Alternatives considered

### Resolve region from `os.environ.get("AWS_REGION")`

What it is: `region_name=os.environ.get("AWS_REGION", "eu-central-1")`.

Why rejected: in production Lambda, `AWS_REGION` is set by the runtime to the function's deployment region. This is the same value as the literal string, IF the Lambda is deployed to eu-central-1. But a developer test environment with `AWS_REGION=us-east-1` set in their shell would silently override the pin. The literal string defends against this class of leak.

### Read region from `config.AWS_REGION` constant

What it is: define `AWS_REGION = "eu-central-1"` in `config.py`; pass `region_name=config.AWS_REGION`.

Why rejected: adds an indirection without adding correctness. A regulator audit that wants to verify the pin must follow the indirection. The literal string at the construction site is more directly verifiable. (`config.py` already houses `MAIN_MODEL` / `CLASSIFIER_MODEL` because those values are referenced in multiple places and benefit from centralization. The region literal is referenced exactly at `BedrockModel(...)` constructions — centralization adds nothing.)

### Pin region via Terraform-only (deployment-level pin)

What it is: rely on the Lambda deployment region being `eu-central-1`; let `BedrockModel` use the implicit boto3 metadata-region resolution.

Why rejected: this is the implicit-resolution path that the literal-string pin specifically rejects. It works in production but fails under test/dev/CI scenarios where the Lambda is not the execution context. Defense-in-depth: pin at BOTH the deployment level (Terraform) AND the application level (this design).

### Use a `BedrockModelConfig` wrapper that validates the region at construction

What it is: a Pydantic model around `BedrockModel` constructor args that enforces `region_name == "eu-central-1"` at runtime.

Why rejected: overengineered. The literal-string pin + grep regression test delivers the same correctness with no new abstraction.

## Open questions

1. **Strands `BedrockModel` exposes the bound region as which attribute?** Spike-era source inspection saw `BedrockModel.config` containing constructor kwargs. Verify against v1.37.0 source at design-006 implementation time. The unit test (sub-decision C) needs a stable read path.

2. **Sonnet calls — single `BedrockModel` or two?** Design-006 deliberates whether the migrated path constructs one `BedrockModel(model_id=MAIN_MODEL, ...)` for Opus calls and a second `BedrockModel(model_id=CLASSIFIER_MODEL, ...)` for Sonnet calls, OR whether a single `Model` instance can switch model IDs per-call. Strands `Agent(model=...)` is bound to one model; multi-model patterns may require separate `Agent` instances or a different SDK affordance. Tracked in design-006.

3. **DEC-064 input-size guard interaction.** The Opus input-size guard (DEC-064) runs before `Agent.invoke(...)`. The migrated code path enters `Agent` only after the guard passes. This is unchanged by the region-pinning concern but flagged because design-006 may rearrange the call order. Cross-reference: design-006 §"Pre-invoke guards."

## Test plan

> Per `.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" expectations.

### 1. Unit test category

- **`tests/test_strands_region_pinning.py`** (NEW, M1 commit) — lower bound ≥ 4 tests:
  - **Construction-site grep regression:** `grep -rn 'BedrockModel(' contract_agent/` returns N matches. Walk every match, parse each `BedrockModel(...)` invocation, assert `region_name="eu-central-1"` (literal-string substring) is present in the kwargs of every match.
  - **Bound-region attribute readback (Pass-2 P3 T08 — runtime-attribute layer):** construct the factory under `LLM_PROVIDER=bedrock`; capture the bound `Agent.model` instance; assert the SDK-exposed region attribute (e.g., `Agent.model.config.region_name` or `Agent.model._region_name` — verify the actual attribute name against Strands v1.37.0 source at M1 implementation time). This catches the failure mode "the construction-site grep passes but Strands' constructor silently rewrites the region kwarg" — independent runtime assertion against the construction-time grep.
  - **Negative: explicit non-eu region rejected (Pass-3 mechanics-disambiguation, post-Pass-2 audit F04 P3):** the construction-site grep test scans files, not runtime objects, so "monkey-patch the factory" is mechanically the wrong framing. The actual pattern is: use pytest's `tmp_path` fixture to create a synthetic file (e.g., `tmp_path / "bad_construction.py"`) containing a bad-pattern line such as `BedrockModel(model_id="x", region_name="us-east-1")`; run the grep regression helper with `cwd=tmp_path` (or with the synthetic file path passed explicitly to the helper's path argument); assert the helper raises `AssertionError` (or whatever assertion class the grep helper uses) AND the error message contains the bad pattern substring `"us-east-1"` (or, more strictly, the literal `region_name="us-east-1"`). This locks the test against itself: a future buggy refactor that weakens the grep regex such that `region_name="us-east-1"` no longer fails would itself fail this negative test.
  - **Sonnet (`CLASSIFIER_MODEL`) construction:** if a separate `BedrockModel(model_id=config.CLASSIFIER_MODEL, ...)` is constructed (per sub-decision D), the same `region_name="eu-central-1"` literal must be present.

### 2. Integration test category

- The integration confidence for region pinning is delivered by the M5 end-to-end test in `tests/test_strands_agent_integration.py` (design-006). When run against the real Bedrock service in dev, the test invokes `Agent.invoke` and confirms the Bedrock response is from the `eu.anthropic.claude-opus-4-6-v1` inference profile. This is operator-driven validation, not a unit test.
- An infra-level integration test (cicd-engineer territory): `aws lambda get-function --function-name governium-{env}-query-handler --region eu-central-1` returns success; `--region us-east-1` returns 404. Flagged here as a cross-territory dependency.

### 3. Regression test (catches drift / future weakening)

- The construction-site grep regression IS the durable invariant. Every future refactor that adds a `BedrockModel` construction site without the literal-string region pin fails the test.
- The runtime-attribute readback test (Pass-2 P3 T08) IS an independent regression layer — even if a buggy Strands version silently swaps `region_name` for `aws_region` and the construction-time grep still passes against the old kwarg name, the runtime attribute readback will detect the mismatch.

### 4. Negative test (failure mode)

- A deliberate non-eu region in any future code (e.g., a developer accidentally writing `BedrockModel(..., region_name="us-east-1", ...)`) is caught by the construction-site grep test.
- A test that explicitly constructs `BedrockModel` without `region_name` at all (defaulting to boto3 metadata-region resolution) MUST fail the grep test (the regex requires `region_name="eu-central-1"` literal at every construction site).

### 5. Phase-boundary game-day assertion

- Sprint 2 close: the construction-site grep test passes against the M1–M6 commit range.
- The runtime-attribute readback test passes against the bound `BedrockModel` constructed in dev.
- Schrems II / GDPR Art.44–46 invariant (DEC-037) preserved end-to-end: a regulator audit can read `grep -rn 'region_name=' claude_architect_lab/contract_agent/` and visually verify every Bedrock construction site is pinned to `eu-central-1`.

## References

- **DEC-037** (`state/DECISIONS_APPEND.md` lines 205–217): EU cross-region inference profiles. Preserved verbatim.
- **DEC-038** (`state/DECISIONS_APPEND.md` lines 221–233): killswitch. Anthropic dormant path operates outside DEC-037 scope (sub-decision E).
- **DEC-039** (`state/DECISIONS_APPEND.md` lines 237–248): per-provider model resolution. Orthogonal.
- **DEC-062** (`state/DECISIONS_APPEND.md`): Sonnet classifier. Region pinning extends to its `BedrockModel` if a separate one is constructed (sub-decision D).
- **DEC-064** (`state/DECISIONS_APPEND.md`): Opus input-size guard. Orthogonal but adjacent — open question 3.
- **ADR #15** (whitepaper §3): LLM access via Bedrock in eu-central-1. Foundation for this design.
- **ADR-001** (`adr-001-strands-adoption.md`): caveat 1 (region pinning explicit). This design implements it.
- **`design-001-bedrock-model-killswitch.md`**: the factory function this design pins region into.
- **`design-006-agent-py-migration.md`**: implementation locus for the unit test and any classifier-model construction.
