# Design-006 — `contract_agent/agent.py` lift-and-shift to Strands `Agent` + `BedrockModel`

**Status:** DRAFT
**Authors:** backend-engineer (drafted 2026-05-03, S19)
**Sprint:** Sprint 2 W1 (with implementation likely spanning W1 → W2 boundary)
**Lens calibration:** **3-lens** (correctness + security + test-quality). Security sub-carve-out (`.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" sub-carve-out items b/d/e/f — IAM scoping pattern via Bedrock invocation, authentication/authorization flow via the killswitch, PII detection pipeline shape via tool-call routing, tenant-isolation boundary primitives via `data_source` threading). This is the migration design for the agent loop itself; the implementation commit will be a high-blast-radius change that touches every call site of the current `agent.py` API surface.

---

## Context

ADR-001 locks the architectural decision: adopt Strands. Designs 001–005 lock the integration mechanics around `BedrockModel` (killswitch, region pinning, PII span scrubbing, version-pin discipline, Guardrails). This design specifies the lift-and-shift mechanics for `contract_agent/agent.py` itself — the 1301-LOC agent loop that today owns the conversation turn loop, tool dispatch, search-cap accounting, escalation gate, confidence walking, and disclosure stamping.

The current `agent.py` shape (verified by `grep -n "^def\|^class" claude_architect_lab/contract_agent/agent.py`):

- `_block_get`, `_validate_tool_input`, `execute_tool`, `execute_tool_with_retry` — tool dispatch primitives
- `_count_search_calls`, `_is_event_response`, `_collect_search_results` — message-history walkers
- `_stamp_disclaimer`, `_is_greeting`, `_sanitize_messages` — message-shape utilities
- `_max_confidence_seen` — DEC-048 confidence walker
- `_is_case_law_question_llm`, `_count_external_calls`, `_has_successful_external_results`, `_any_external_provider_enabled`, `_should_offer_external_search` — DEC-047 escalation gate predicates
- `_get_tools_for_call` — DEC-022 search-cap accounting + DEC-047 5-condition gate
- `_extract_tools_called`, `_extract_tier` — message-extraction utilities
- `_run_tool_loop` — the conversation turn loop
- `handle_message` — public entry point (called by `handler.py::lambda_handler`)

`handle_message` is the single public API. It accepts `(user_message: str, messages: list, data_source, ...)` and returns the final response + final `messages` list. The caller (handler) does not see `_run_tool_loop` or any internal state.

The migration's principle: **preserve `handle_message`'s signature and external contract; replace the internals with Strands primitives.** All security invariants (DEC-019, -022, -034, -035, -038, -039, -043, -047, -048, -050) preserve verbatim.

This is "lift-and-shift" per ADR-001 sub-decision D — operator pushed back on the staged-migration alternative; main-chat conceded. Implementation lands as a single feature branch with reroll path to `feature/strands-spike` HEAD.

## Decision

### Sub-decision A — File-by-file migration plan

The migration is a single coherent commit set on a feature branch (operator-named at implementation time; default `feature/strands-migration`). Sub-commits within the branch:

1. **Commit M1 — Strands install + factory function.** Add `strands-agents==1.37.0` + `strands-agents-tools==0.5.1` to `requirements.txt`. Generate `requirements-lock.txt` (per design-004). Implement `contract_agent/llm_client.py::build_strands_model()` per design-001. Add a unit test asserting the killswitch-aware factory shape. NO call-site changes yet.

2. **Commit M2 — Telemetry bootstrap + PII scrubber.** Add `contract_agent/telemetry/__init__.py`, `contract_agent/telemetry/pii_scrubbing_processor.py`, `contract_agent/telemetry/bootstrap.py` per design-003. Add tests `tests/test_pii_scrubbing_span_processor.py`. The bootstrap is callable but NOT YET wired into the Lambda boot path.

3. **Commit M3 — Tool-decorator wrapping.** Wrap each existing tool function (`determine_procedure`, `calculate_deadline`, `generate_notice`, `search_contract`, `search_external_case_law`) in Strands' `@tool` decorator (or equivalent — the `Strands.tools.decorator.tool` per spike §3.2 module map). The decorated functions live in a new `contract_agent/tools/strands_adapters.py` (NEW) that imports the existing tool implementations from `contract_agent/tools/` and re-exports them with the decoration applied. The existing dispatch surface (`agent.execute_tool`) is unchanged in this commit; the decorated copies coexist, untested in the runtime path.

4. **Commit M4 — Migrated `agent.py` (the load-bearing commit).** Rewrite `agent.py::handle_message` to use Strands primitives. The internal helpers (gate predicates, confidence walker, disclosure stamper) move into module-level functions or are pulled into Strands plugin hooks per the per-invariant decisions in sub-decision B. The old `_run_tool_loop` / `_get_tools_for_call` / `execute_tool` are deleted. The killswitch factory (M1) is wired in. The telemetry bootstrap (M2) is wired in. The decorated tools (M3) become the live tool registry. Test impact (sub-decision F) lands here.

5. **Commit M5 — Handler integration test + killswitch smoke.** Update `handler.py` if needed (likely zero changes — `handle_message` signature preserved). Add an integration test that exercises `handle_message` end-to-end against a mocked Strands `Agent`. Add a deliberate killswitch-flip smoke test (`tests/test_killswitch_smoke.py`) that sets `LLM_PROVIDER=anthropic`, monkey-patches `AnthropicModel` to return canned responses, and asserts the audit record's `model_id` reflects the Anthropic model ID per DEC-039.

6. **Commit M6 — Bedrock Guardrails Phase 1 wiring.** Per design-005: extend `build_strands_model()` to plumb guardrail env vars; update audit-record schema for `guardrail_intervened` field; add tests `tests/test_strands_guardrails.py`. This commit may be deferred to W2 if Phase 1 implementation in the live Lambda is not ready (Terraform Guardrails resource provisioning is infra-engineer territory). The gating: M6 cannot land until the Terraform guardrails resource is provisioned in dev (otherwise the env vars are empty strings and the new wiring is no-op'd by sub-decision C in design-005 — tested but not exercising the live guardrail path).

Each commit is independently auditable per the phase-calibrated audit discipline. M1–M3 are 1-lens correctness in pre-beta phase (per `.claude/rules/orchestration.md`); M4–M6 hit the security carve-out and require full lens set.

### Sub-decision B — Per-invariant locus decisions

ADR-001 §Open Question 1 deferred per-invariant locus to this design. The decisions:

| Invariant | Locus in migrated path | Rationale |
|---|---|---|
| **DEC-019** zero-search keyword block + defense-in-depth banned-token allowlist | **Inline in `agent.py`** — preserved as a pre-Strands-invoke guard inside `handle_message`. The keyword check runs against `user_message` and against tool inputs before any `Agent.invoke(...)`. | Zero-search is not a tool-filtering decision (it is a universal precondition on every turn). Inline-in-`handle_message` is closer to a Lambda-handler invariant than to a tool-loop concern. Keeps the invariant grep-able from one place. The banned-token tuple lives in `contract_agent/agent.py` per the existing DEC-031 allowlist entry. |
| **DEC-022** search cap at 4 (+4 internal for events) | **Strands tool-filter plugin** — implements the dynamic tool list per turn. `_count_search_calls` walker stays as a helper module-level function; the plugin reads it on each tool-list-build to decide whether to drop `search_contract`. | Tool filtering is a core Strands affordance; this aligns with the SDK abstraction. |
| **DEC-023** system prompt YAML | Read at boot, passed into `Agent(system_prompt=...)` | Direct SDK affordance. |
| **DEC-024** TenantScopedPiiStore adapter | Orthogonal — `data/pii.py` and `pii_llm.py` unchanged. The adapter is consumed via `data_source` threading. | Not an agent-loop concern. |
| **DEC-034 / DEC-035** HMAC audit trail | Post-loop — `compliance.build_audit_record` called after `Agent.invoke(...)` returns. Unchanged. | Audit record is built outside the loop today; same after migration. |
| **DEC-038** killswitch | Factory function (per design-001). | Constructor-time decision. |
| **DEC-039** per-provider model resolution | Inline at disclosure-stamp + audit-record-build sites. `_stamp_disclaimer` retained; `compliance.build_audit_record` retained; both call `resolve_main_model()`. | Same as today; the resolution helper is provider-agnostic. |
| **DEC-043** 3-level killswitch hierarchy for external search | Inline in `_should_offer_external_search` (consumed by gate predicate). Tool-filter plugin reads the predicate. | Existing helper preserved verbatim. |
| **DEC-047** 5-condition escalation gate + dispatcher re-check | **Tool-filter plugin** for the 5-condition gate (drops `search_external_case_law` from tool list when conditions fail). **Inline at the start of the `@tool`-decorated `search_external_case_law` function** for the dispatcher re-check. Both layers preserved (defense-in-depth). | The filter is an SDK affordance; the re-check is a guard inside the tool function (Strands' `@tool` decorator does not interpose between dispatch and execution, so the re-check inside the function body is the right hook). |
| **DEC-048** confidence walking via `_max_confidence_seen` | Module-level function, called by the DEC-047 tool-filter plugin. Unchanged. | Already a pure function. |
| **DEC-050** trust-boundary XML wrapping | Orthogonal — wrapping happens in `data/external/router.py` before tool result returns to the agent loop. Unchanged. | Not an agent-loop concern. |

### Sub-decision C — Pre-invoke guards and post-invoke processing

`handle_message` shape after migration:

```
def handle_message(user_message, messages, data_source, ...) -> tuple[str, list]:
    # 1. PRE-INVOKE GUARDS (inline; preserve DEC-019 + DEC-064 + invariants)
    _zero_search_block(user_message)              # DEC-019
    _check_input_size(user_message)               # DEC-064 (Opus input-size guard)
    sanitized_messages = _sanitize_messages(messages)

    # 2. AGENT CONSTRUCTION (cached per-cold-start; design-001 factory)
    agent = _get_agent_instance(data_source)      # caches Agent across warm invocations

    # 3. INVOKE LOOP (Strands handles tool dispatch + retries internally)
    try:
        response = agent.invoke(user_message, messages=sanitized_messages)
    except GuardrailIntervened as e:              # DEC-005-design (M6 commit)
        return _build_guardrail_blocked_response(e), sanitized_messages
    except BedrockTimeout as e:                   # DEC-065 fail-closed
        return _build_failure_response(e), sanitized_messages

    # 4. POST-INVOKE PROCESSING
    final_text = _stamp_disclaimer(response.text, ...)   # DEC-039 + Art.50
    audit_record = compliance.build_audit_record(...)    # DEC-034 / DEC-035
    return final_text, response.messages
```

Lines marked `# DEC-XXX` are the load-bearing invariants. Each line is grep-able; each carries a comment citing its DEC for future-maintainer auditability.

### Sub-decision D — Agent instance caching

`_get_agent_instance(data_source)` caches the `Agent` per-process to amortize the ~290 ms cold-init framework cost across warm invocations. The cache is a module-level singleton initialized lazily on first call:

```
_AGENT_SINGLETON: Agent | None = None

def _get_agent_instance(data_source) -> Agent:
    global _AGENT_SINGLETON
    if _AGENT_SINGLETON is None:
        _AGENT_SINGLETON = Agent(
            model=build_strands_model(),
            tools=_load_decorated_tools(data_source),
            system_prompt=_load_system_prompt_yaml(),
            ...
        )
    return _AGENT_SINGLETON
```

`data_source` is threaded into tool decorations at construction time (closure-captured). This means the same `Agent` instance handles every request for the warm container — which is correct because the `data_source` is a `ContractSource` reference that handles its own per-tenant collection routing internally (no per-request rebinding needed).

**Caveat — per-tenant isolation:** the cached `Agent` does not embed tenant_id at construction. Tenant-scoping happens INSIDE `data_source.search()` via the collection-name construction (DEC-023 patterns). The agent's `messages` list is per-request. The agent has no per-tenant state. Verified-safe under current architecture; flagged for review when per-tenant per-EFS-mount infrastructure (Sprint 1 W2 carry-forward) lands and tenant-scoping moves to the `data_source` injection point.

### Sub-decision E — Cold-start budget

Per the spike's measurements:

- Strands `init_total` p99 = 575 ms (framework cost only)
- Bedrock cold-invoke wall p99 = 14994 ms (dominated by Bedrock-side variance, NOT framework)
- The 15 s P0 cold-start threshold applies to framework cold-init, NOT end-to-end wall-clock
- Framework cold-init (575 ms p99) is comfortably under the threshold

The migrated path's expected cold-start posture: ~290 ms framework overhead added vs the existing direct-`invoke_model` path (398 ms vs 113 ms for module imports per spike §2.5). End-to-end wall-clock is dominated by Bedrock latency in BOTH paths; the framework delta is small relative to the Bedrock variance.

**Re-bench requirement:** the spike ran in RIE on a workstation, NOT on real Lambda. Sprint 2 must include a re-bench in dev environment. Specifics:
- Deploy M1–M5 to dev Lambda
- Run a cold-invoke loop (force cold via env-var bump per spike §2.1) with n≥30 iterations
- Compare init_total + first-invoke wall against pre-migration baseline (also re-benched on real Lambda for parity)
- If real-Lambda cold-init exceeds operator-set thresholds, escalate before M6 lands.

### Sub-decision F — Test impact

The current pytest baseline is **757 backend tests + 64 frontend vitest = 821 total** (per `state/STATUS_UPDATE.md` last update). The migration affects:

**Tests that mock `llm_client.invoke()` directly:**
- ~25–35 tests (estimated; verified via `grep -rn 'llm_client.invoke' claude_architect_lab/tests/` at implementation time)
- These tests rebuild against the new public interface: `Agent.invoke(...)` mock. The mocking pattern is similar (patch the `Agent` class on `contract_agent.agent` module) but the mock's return-value shape is the Strands `Agent.invoke()` return shape, not the Anthropic-format dict.

**Tests that assert against `_run_tool_loop` / `_get_tools_for_call` / `execute_tool` shape:**
- ~10–15 tests (estimated)
- These tests need rewriting because the targets are deleted in M4. They are replaced with tests that assert against `Agent.invoke(...)` behavior + the tool-filter plugin's dynamic tool list.

**Tests that assert against the message-history walkers + gate predicates (`_max_confidence_seen`, `_should_offer_external_search`, etc.):**
- ~20–30 tests
- These are PRESERVED — the helpers stay as module-level functions per sub-decision B. Test imports may need a path update if the helpers move to a sibling module.

**Tests that assert against tool functions directly (`determine_procedure`, `calculate_deadline`, etc.):**
- Unchanged — the tools' internal logic is unchanged; only the dispatch mechanism changes.

**Brand regression wall (DEC-031 + DEC-056):**
- The wall's pytest module continues to scan every file under `claude_architect_lab/` for the DEC-031 + DEC-056 banned-token tuple. The new `contract_agent/telemetry/` and `contract_agent/tools/strands_adapters.py` modules are scanned automatically; no allowlist additions. The new `claude_architect_lab/docs/strands-integration/` design docs MUST NOT contain any banned-token literal — references to the wall and the underlying brand surface should be by DEC number only. The wall fires on any literal hit in any non-allowlisted path.

**New tests added by the migration:**
- `tests/test_strands_factory.py` — design-001 factory tests
- `tests/test_pii_scrubbing_span_processor.py` — design-003 processor tests
- `tests/test_strands_region_pinning.py` — design-002 pinning tests + grep-regression test
- `tests/test_strands_guardrails.py` — design-005 guardrails tests (M6)
- `tests/test_killswitch_smoke.py` — M5 deliberate killswitch flip
- `tests/test_strands_agent_integration.py` — M5 end-to-end integration test against mocked `Agent`

**Estimated test count after migration:** ~770–790 backend tests (757 baseline + ~30 new + a few deletions for tests against deleted functions). The pytest invariant remains "all green on every commit"; if any test we don't intentionally touch starts failing, that is a P0 finding.

### Sub-decision G — Killswitch smoke (M5 commit)

`tests/test_killswitch_smoke.py` (NEW) exercises the dormant Anthropic SDK fallback that has not been touched since the Bedrock migration. The test:

1. Sets `LLM_PROVIDER=anthropic` via `monkeypatch.setenv`.
2. Re-imports `contract_agent.config` to pick up the new env value.
3. Constructs the factory; asserts an `AnthropicModel` instance is returned.
4. Mocks `AnthropicModel.invoke(...)` to return a canned response.
5. Calls `handle_message(...)` end-to-end.
6. Asserts:
   - The response carries the Art.50 stamp with the Anthropic model ID per DEC-039.
   - The audit record's `model_id` field reflects the Anthropic model ID.
   - The HMAC field on the audit record is non-empty and computed under `v1` per DEC-035.
   - No Bedrock client was constructed (assert via mock side-effect).

This test does NOT require live AWS or Anthropic credentials — it monkey-patches the SDK to return canned responses. Live-credential smoke tests are deployment-time validation, tracked separately.

### Sub-decision H — Reroll path

If the migration discovers a blocker in M4 or later, the reroll is:

1. Branch `feature/strands-spike` HEAD (`c119483` at design-doc time) is the last known-good pre-migration state.
2. Operator can `git checkout feature/strands-spike` to revert.
3. The `BACKEND_STATE.md` reflects the reroll in the next scribe Mode A.
4. The Sprint 2 plan revises with whichever blocker was discovered — this design doc's locks are not retroactively invalidated; the discovery is its own deliberation.

If the migration discovers a blocker AFTER M5 has merged (live in dev), the reroll is more involved:
- `LLM_PROVIDER=anthropic` flip restores the dormant Anthropic SDK path (DEC-038), which provides service availability while the migration is rolled back.
- Code revert is its own operator-judged commit.
- This is the load-bearing reason DEC-038 says "DO NOT CHANGE" — the dormant path is the safety net for migrations like this one.

## Consequences

**Positive:**
- `agent.py` collapses to ~300–400 LOC of business logic (gate predicates, message walkers, pre/post-invoke guards) wrapped around the Strands SDK loop. The 1301-LOC current size shrinks ~70%.
- All security invariants enumerated in §Sub-decision B preserve verbatim, with the locus tracked per-invariant.
- Killswitch flip becomes a constructor swap; complexity drops.
- Bedrock Guardrails wiring becomes a constructor kwarg; defense-in-depth gain at minimal cost.
- OTel instrumentation becomes available with PII scrubber as the safety layer.
- Test impact is estimated and bounded; no test count regression expected.
- Reroll path is preserved via DEC-038 killswitch + branch protection.

**Negative:**
- High-blast-radius commit set. M4 is the load-bearing rewrite of `agent.py`; the test rewrite touches dozens of test files. A single bug in M4 affects every conversation turn.
- Cold-start cost increases ~290 ms framework-side (acceptable per spike; re-bench required on real Lambda before locking).
- New dependency surface (Strands + transitive). CVE response process (design-004) is the mitigation.
- Killswitch path has been dormant since the Bedrock migration; M5 smoke test is the first time we exercise it explicitly. If the smoke discovers a regression in the dormant path, it gets fixed pre-migration, not post.
- Audit-record schema gets a new optional field (`guardrail_intervened`) in M6. Backward-compat preserved per design-005 sub-decision G; verifier tested.
- Test count delta is "few new tests, few deleted tests, many tests rewritten" — net count likely +20 to +30. The risk is in the rewrite quality, not the count.

**Invariants preserved (verbatim, with locus per sub-decision B):**

DEC-019, DEC-020, DEC-022, DEC-023, DEC-024, DEC-025, DEC-034, DEC-035, DEC-037, DEC-038, DEC-039, DEC-041, DEC-043, DEC-046, DEC-047, DEC-048, DEC-050, DEC-059, DEC-060, DEC-062, DEC-064, DEC-065. None weakened. DEC-036 is amended at ADR-001 (not weakened — abstracted).

**Invariants weakened:** DEC-036 (amended per ADR-001, not weakened). Strands `BedrockModel` calls `converse` / `converse_stream` instead of `invoke_model`. The wire-format-parity rationale of the original DEC-036 is replaced by the higher-level Model-interface-parity rationale.

## Alternatives considered

### Per-tool decorator instead of per-Lambda Agent caching

What it is: rebuild the `Agent` on every `handle_message` call instead of caching at the module level.

Why rejected: 290 ms framework overhead per call vs once per cold-start. Pre-beta this is acceptable cost-wise but unnecessarily expensive given the cache is trivially safe (sub-decision D verified no per-tenant state in the Agent).

### Migrate `agent.py` over multiple sprints (staged)

What it is: M1–M3 in Sprint 2 W1; M4 in Sprint 2 W3; M5–M6 in Sprint 2 W5.

Why rejected: ADR-001 §Sub-decision D — operator pushed back on staged migration. Pre-beta exploration phase, three synthetic tenants, no live traffic to shadow-mirror against. Lift-and-shift is the agreed approach.

### Keep `_run_tool_loop` and inject Strands `BedrockModel` as a drop-in `llm_client.invoke()` replacement

What it is: replace `llm_client.invoke()` internals with a thin `BedrockModel.invoke()` wrapper; keep `_run_tool_loop` unchanged.

Why rejected: this captures the killswitch benefit but loses the architectural simplification. The 1301-LOC `agent.py` stays. Bedrock Guardrails integration is bolted on. OTel instrumentation requires its own wiring. The migration's value is the SDK-managed loop, not a single component swap.

### Use the existing `llm_client.invoke()` interface; no Strands at all

What it is: status quo. Defer Strands to a future sprint.

Why rejected: ADR-001 commits to Sprint 2 W1 adoption per S18 WU-17 operator decision. Deferring is a separate operator deliberation; this design implements the locked decision.

## Open questions

1. **Strands `Agent` constructor signature for plugins / tool registry / system prompt — verify against v1.37.0 source at implementation time.** Sub-decision D's pseudo-code is structural; the kwarg names may differ.

2. **Tool-filter plugin shape — Strands plugin API surface.** Sub-decision B references `Strands tool-filter plugin` for DEC-022 and DEC-047 gate logic. The plugin API in v1.37.0 needs to be verified at implementation time. If the affordance is not present (or named differently), fall back to inline tool-list construction in `_get_agent_instance` (rebuilt per-call) — losing some of the cache benefit but preserving the invariant.

3. **`Agent.invoke(...)` exception types — `GuardrailIntervened`, `BedrockTimeout`, etc.** Verify Strands' exception taxonomy at v1.37.0. Sub-decision C's pseudo-code names are placeholders.

4. **Per-tenant Agent caching when per-tenant EFS architecture lands.** Sprint 1 W2 carry-forward (tenant-stack Day 4) introduces per-tenant Lambdas. The current single-tenant cached Agent is still correct because each per-tenant Lambda is a different runtime container. But if a future architecture moves to a single-Lambda multi-tenant pattern (rejected per Tenant-stack arch lock), the cache invariant breaks. Documented for forward-vigilance.

5. **Cold-start re-bench mechanics — specifics deferred to Sprint 2 W2 or W3.** The spike's bench script (`bench.sh`) is the basis. Re-running on real Lambda requires a deployment + an iteration loop. Operator-judged whether to use the same n=20 or scale up to n=100 for meaningful p99.

6. **Audit-record `guardrail_intervened` field in DEC-035 verifier compatibility.** Verifier reads `hmac_key_version` and computes HMAC over `content_hmac` scope. The new field does not enter the HMAC scope — verified-compatible with old records that lack the field. Tracked for M6 implementation.

7. **`AnthropicModel` adapter — kwarg surface from current dormant fallback.** Verify at M5 implementation time: `AnthropicModel(api_key=..., model=...)` parity with current `anthropic.Anthropic(api_key=...).messages.create(model=..., ...)` patterns. Maximum-tokens, temperature, system prompt threading — all need to translate cleanly.

8. **Lambda image-size impact.** Strands SDK + transitive deps (~20 MiB working memory per spike §2.4) will increase the container image size. Current image is ~3.9 GB per `state/SYSTEM_STATE.md`. Marginal increase (~10–30 MB) is below noise but tracked for the M1 commit's image-build verification.

9. **`mcp` default-dep import-time cost.** The spike noted `mcp` is imported transitively but unused on the Bedrock path. If a future Strands version makes `mcp` lazy-imported, framework cold-init drops further. If we proactively want to suppress it, options include (a) use `pip install --no-deps strands-agents && pip install <minimal deps>` style installation, (b) submit an upstream PR to lazy-import. Tracked as a perf optimization, not blocking.

10. **Performance lens findings on M4 commit.** When M4 lands and triggers the security carve-out 4-lens audit, the performance-auditor will flag (a) the cold-start cost vs DEC-064 timeout budgets, (b) the agent-cache pattern, (c) Bedrock latency interaction. The design here pre-empts most concerns, but the auditor's findings are the gating signal.

## References

- **DEC-019** through **DEC-067** as cited in §Sub-decision B and §Consequences. Each invariant's source: `regulatory_sources/Governium_WhitePaper_v1_6.md` §3 OR `state/DECISIONS_APPEND.md`.
- **ADR-001** (`adr-001-strands-adoption.md`): the parent ADR; this design implements its lift-and-shift commitment.
- **`design-001-bedrock-model-killswitch.md`**: factory function and killswitch mechanics. M1 commit.
- **`design-002-region-pinning.md`**: region pinning at the factory call site. M1 commit.
- **`design-003-pii-span-scrubbing.md`**: telemetry bootstrap and PII span processor. M2 commit.
- **`design-004-version-pin-discipline.md`**: dependency pinning + lock file. M1 commit.
- **`design-005-bedrock-guardrails-integration.md`**: Guardrails Phase 1 wiring. M6 commit.
- **Strands de-risking spike** (`claude_architect_lab/docs/spikes/strands-derisking-2026-04-29.md`): empirical foundation. Cold-start budget, no-phone-home verification, OTel surface analysis.
- **Sprint 2 plan** (`docs/beta-definition-and-ship-plan.md`): the ship plan this migration implements.
- **`state/sessions/2026-04-26-session18.md`** + **`state/sessions/2026-05-03-session19.md`**: the operator decision lineage.
- **Tenant-stack arch lock** (user memory `tenant_stack_arch_lock_apigw_cognito.md`): Sprint 1 / Sprint 3 architecture commitment that interacts with sub-decision D's Agent caching note.
