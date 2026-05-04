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

5. **Commit M5 — Handler integration test + killswitch smoke.** Update `handler.py` if needed (the `handle_message` signature now carries `tenant_id` and `session_id` explicit kwargs per Sub-decision G — handler must thread these from the validated JWT claim). Add an integration test that exercises `handle_message` end-to-end against a mocked Strands `Agent`. Add a deliberate killswitch-flip smoke test (`tests/test_killswitch_smoke.py`) per Sub-decision H.1 that sets `LLM_PROVIDER=anthropic`, monkey-patches `AnthropicModel` to return canned responses, and asserts the audit record's `model_id` reflects the Anthropic model ID per DEC-039. The live-credential smoke (Sub-decision H.2) is operator-driven post-deployment validation, NOT part of M5's CI test surface.

6. **Commit M6 — Bedrock Guardrails Phase 1 wiring.** Per design-005: wire call-time `guardrailConfig` injection at the per-request agent-construction site (per design-005 sub-decision C — call-time, NOT constructor-bound); update audit-record schema for the three-state `guardrail_status` field (per design-005 sub-decision D); add tests `tests/test_strands_guardrails.py`. This commit may be deferred to W2 if Phase 1 implementation in the live Lambda is not ready (Terraform Guardrails resource provisioning is infra-engineer territory). The gating: M6 cannot land until the Terraform guardrails resource is provisioned in dev (otherwise the env vars are empty strings and the new wiring stamps `guardrail_status: "not_wired"` per design-005 sub-decision D — tested but not exercising the live guardrail path).

Each commit is independently auditable per the phase-calibrated audit discipline. M1–M3 are 1-lens correctness in pre-beta phase (per `.claude/rules/orchestration.md`); M4–M6 hit the security carve-out and require full lens set.

### Sub-decision B — Per-invariant locus decisions

ADR-001 §Open Question 1 deferred per-invariant locus to this design. The decisions:

| Invariant | Locus in migrated path | Rationale |
|---|---|---|
| **DEC-019** zero-search keyword block + defense-in-depth banned-token allowlist | **Two sites** (defense-in-depth, verbatim port of today's pattern): (a) inline in `handle_message` — `_zero_search_block(user_message)` at function entry, BEFORE `Agent.invoke(...)`. (b) inline in the `@tool`-decorated `search_contract` body — `_zero_search_block(query)` as the first line of the wrapped tool function, evaluated by Strands DURING the loop when the model emits a tool call. | Zero-search is not a tool-filtering decision (it is a universal precondition on every turn). Site (a) catches user-typed banned tokens; site (b) catches model-fabricated banned tokens emitted as tool inputs. Tool inputs do NOT exist at `handle_message` entry (the model emits them during the loop), so a single-site guard at site (a) would miss the model-fabricated case. Verbatim port of the existing dispatcher re-check pattern. The banned-token tuple lives in `contract_agent/agent.py` per the existing DEC-031 allowlist entry. |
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
def handle_message(user_message, messages, data_source, tenant_id, session_id, ...) -> tuple[str, list]:
    # 1. PRE-INVOKE GUARDS (inline; preserve DEC-019 invariants at handler entry)
    _zero_search_block(user_message)              # DEC-019 — site (a): user_message at handle_message entry
    sanitized_messages = _sanitize_messages(messages)

    # 2. AGENT CONSTRUCTION (per-request rebuild — see sub-decision D + G)
    agent = _get_agent_instance(data_source)      # rebuilds Agent per request; data_source closure-captured

    # 3. INVOKE LOOP (Strands handles tool dispatch + retries internally)
    try:
        response = agent.invoke(user_message, messages=sanitized_messages)
    except GuardrailIntervened as e:              # design-005 sub-decision D (M6 commit)
        return _build_guardrail_blocked_response(e), sanitized_messages
    except BedrockTimeout as e:                   # DEC-065 fail-closed
        return _build_failure_response(e), sanitized_messages

    # 4. POST-INVOKE PROCESSING
    final_text = _stamp_disclaimer(response.text, ...)   # DEC-039 + Art.50
    audit_record = compliance.build_audit_record(...)    # DEC-034 / DEC-035
    return final_text, response.messages
```

Lines marked `# DEC-XXX` are the load-bearing invariants. Each line is grep-able; each carries a comment citing its DEC for future-maintainer auditability.

**DEC-019 zero-search guard scope (Pass-2 disambiguation, post-Pass-1 audit S02 P2):** the DEC-019 keyword check runs at TWO sites (defense-in-depth; both layers preserved verbatim from today):

- **Site (a) — `handle_message` entry:** `_zero_search_block(user_message)` runs against the raw user message before any `Agent.invoke(...)` call. This is the "every turn carries a clean user message" precondition. Shown in the pseudo-code above.
- **Site (b) — `@tool`-decorated `search_contract` first-line guard:** the wrapped `search_contract` function (in `contract_agent/tools/strands_adapters.py` per sub-decision A's M3 commit) re-runs `_zero_search_block(query)` on its `query` parameter as the first line of its body. The model emits the `query` string DURING the loop (after `Agent.invoke(...)` begins but before the tool actually runs), so the user-message-level check at site (a) cannot catch a model-fabricated banned-token query. The tool-function-level check at site (b) catches it. Verbatim port of the existing dispatcher re-check pattern (DEC-019 + DEC-047 share this defense-in-depth shape).

**`_check_input_size` removed from this surface (Pass-2 correction, post-Pass-1 audit F04 P2):** an earlier draft of this design's pseudo-code referenced `_check_input_size(user_message)` as a DEC-064 guard at `handle_message` entry. Today's `agent.py` has no such helper. DEC-064 (Opus input-size guard) is enforced inside `pii_llm._detect_script_for_estimation()` and at the Bedrock-call layer when token-count estimation triggers a fall-back routing decision. It is orthogonal to the agent-loop entry; it does not run at `handle_message` boundary today and the migration does not introduce a new guard there. The pseudo-code above accordingly omits `_check_input_size`.

### Sub-decision D — Agent instance lifecycle (no module-level singleton)

**Pass-2 correction (post-Pass-1 audit S01 P0):** an earlier draft of this design proposed caching the `Agent` instance in a module-level singleton with `data_source` closure-captured at construction time. That posture is **UNSAFE in the current shared-Lambda runtime** and is rejected here.

**Runtime distinction (load-bearing):**
- Today's runtime is a SHARED-Lambda model: a single `governium-{env}-query-handler` Lambda processes requests for all tenants. The handler resolves `tenant_id` from the JWT on each invocation; downstream code (PII adapter, ContractSource, audit-record builder) re-binds per-request to that tenant.
- Sprint 1 W2 Day 4 deliverables introduce **per-tenant Lambdas** (one Lambda per tenant, isolated execution environments, per-tenant EFS access points, per-tenant CMKs). In that runtime each Lambda container handles exactly one tenant's traffic; closure-captured tenant state in a singleton would be safe.
- The migration commit M5 (this design's load-bearing rewrite) **MUST gate on per-tenant Lambdas being live in dev**: tenant-stack `terraform apply` complete + `state/INFRA_STATE.md` reflecting the new per-tenant routing + a smoke test confirming a Lambda container only ever sees one tenant's traffic.

**The lock — no module-level Agent singleton.** Even when per-tenant Lambdas land, this design rejects module-level Agent caching. The Agent is rebuilt per request inside `_get_agent_instance(data_source)`:

```
def _get_agent_instance(data_source) -> Agent:
    # NO module-level cache. Rebuild on every handle_message invocation.
    return Agent(
        model=build_strands_model(),
        tools=_load_decorated_tools(data_source),
        system_prompt=_load_system_prompt_yaml(),
        ...
    )
```

Rationale:
- The cold-init cost of `Agent` construction (~290 ms framework + tool decoration) is small relative to Bedrock-side variance (~1–15 s wall per invocation per spike §2.5).
- Rebuild-per-request preserves the existing per-request tenant-isolation contract verbatim. No closure-captured `data_source`, no aliasing risk, no need to reason about warm-container state mutation.
- The `data_source` parameter is passed into tool decoration at request-build time. Each `handle_message` invocation constructs its own `Agent` with its own bound `data_source` reflecting the current request's tenant scope.
- Module-level boto3 clients (the Bedrock runtime client built INSIDE `BedrockModel`) and the loaded YAML/JSON system-prompt content (read once at boot) are still amortized at the Python module-import layer — only the `Agent` orchestration object is rebuilt.

**Alternatives considered (and rejected for this design):**
- **(R1) Module-level singleton with closure-captured `data_source`** — cross-tenant leak under shared-Lambda runtime; rejected. (This is the posture an earlier draft proposed; Pass-1 audit S01 flagged it.)
- **(R2) Module-level singleton with `tenant_id`/`session_id` read from a request-scoped `contextvars.ContextVar`** — viable but adds complexity (every `@tool` function must read the contextvar; every `handle_message` entry must set it; thread-safety considerations under Lambda's single-threaded event loop are favorable but the wiring is non-trivial). Tracked in §Open questions for Phase 2 if cold-init cost ever becomes load-bearing.
- **(R3) Per-tenant LRU cache `{tenant_id: Agent}` with size cap** — opaque eviction semantics + still requires per-request lookup; rebuild-per-request is simpler and the cost delta is negligible.

**Lock:** this design adopts **rebuild-per-request (no caching)**. The `_get_agent_instance` name is preserved as the public surface in case future work re-introduces caching with proper tenant-scoping; today the implementation is a constructor wrapper.

The new Sub-decision G below documents how `tenant_id` and `session_id` propagate from JWT through `handle_message` to the `@tool`-decorated functions per request.

### Sub-decision G — Tenant-isolation invariant: `tenant_id` / `session_id` threading

> **Section ordering note (Pass-2):** Sub-decision G is placed inline after D (rather than after F as alphabetical order would suggest) because G's content is conceptually inseparable from D's per-request rebuild semantics — both govern Agent construction lifecycle. Sections E (Cold-start budget) and F (Test impact) follow G; the original "Sub-decision G — Killswitch smoke" is renumbered to Sub-decision H (further below). The original "Sub-decision H — Reroll path" is renumbered to Sub-decision I.

The agent loop's tenant-isolation invariant under Strands is preserved by REQUEST-SCOPED parameter threading. No closure-captured tenant state, no module-level tenant cache, no implicit context.

**Threading path per request:**

1. **`handler.py::lambda_handler`** receives the API Gateway event. It extracts `tenant_id` from the validated JWT claim (`custom:tenant_id`, per `auth.py`) and `session_id` from the request body or DynamoDB session lookup. These are explicit Python locals at handler scope.

2. **`agent.py::handle_message(user_message, messages, data_source, tenant_id, session_id, ...)`** receives both as explicit kwargs. The signature today threads `data_source` (which carries per-tenant collection routing); under the migration the signature additionally carries `tenant_id` and `session_id` as explicit kwargs (or, equivalently, `data_source` is a richer object that exposes `data_source.tenant_id` / `data_source.session_id` properties — the choice is operator-judged at M4 implementation time and does not change the invariant).

3. **`_get_agent_instance(data_source)`** rebuilds the `Agent` with `tools=_load_decorated_tools(data_source)`. The decorated tools are built per-request with the request's `data_source` reference closure-captured. Because the Agent is rebuilt per request (sub-decision D), the closure capture is request-scoped and dies with the `handle_message` return.

4. **`_load_decorated_tools(data_source)`** wraps each tool function (e.g., `search_contract`, `search_external_case_law`) in Strands' `@tool` decorator AND closure-captures `data_source`. The wrapped function signature is what Strands' Agent calls; internally it calls the underlying tool implementation with `data_source` (and via `data_source`, the tenant-scoped collection name, the tenant-scoped PII adapter, the tenant-scoped DynamoDB pagination key).

5. **At tool-execution time**, the `@tool`-decorated function executes inside `Agent.invoke(...)`. It has access to `data_source` (closure) and to the model-supplied `query`/`tier`/etc. arguments. Tenant scoping flows through `data_source.search(query, ...)` → tenant-scoped ChromaDB collection → tenant-scoped reranker → tenant-scoped result return. Verified by the existing collection-name construction tests at `tests/test_data_source_tenant_scoping.py` (or its successor; the test file may be renamed during M4 — the invariant is the same).

6. **At audit-record build time**, `compliance.build_audit_record(..., tenant_id=tenant_id, session_id=session_id, ...)` receives both as explicit kwargs. The HMAC scope (DEC-034) covers `content_hmac` + `tenant_id` + `session_id`; verbatim from today.

> **Test file naming convention (Pass-3 disclaimer, post-Pass-2 audit F13 P2):** Test file names referenced below (and elsewhere in this doc — e.g., `tests/test_audit_tenant_id_leak.py`, `tests/test_data_source_tenant_scoping.py`, `tests/test_resolve_main_model.py`, `tests/test_audit_record_verifier.py`) are **forward-pointers** — at M4 implementation time, the engineer may either (a) create new test files with these names OR (b) extend existing test files (for example, `tests/test_compliance.py::TestHmacAuditTrail` instead of `tests/test_audit_tenant_id_leak.py`, or `tests/test_llm_client.py::TestResolveMainModel` instead of `tests/test_resolve_main_model.py`). The invariant is preserved regardless of file path; the lower-bound test-count table in §Sub-decision F enumerates the per-file lower bounds, and any consolidation into an existing test module preserves those counts as a per-class lower bound on the consolidated module.

**Invariants this preserves:**

- Per-request Agent construction means there is no warm-container state where one tenant's `tenant_id` could leak into another tenant's `Agent` invocation. (Compare against the rejected R1 singleton posture, which would have closure-captured one tenant's `data_source` and reused it across all subsequent warm-container requests.)
- The tenant scoping at the data layer (`data_source.search()` via the collection name) is the SAME data-layer scoping used today; the migration does not alter it.
- The audit-record `tenant_id` field is explicit-kwarg-threaded, not implicit-context-read; the future test `tests/test_audit_tenant_id_leak.py` (or its successor at `tests/test_compliance.py::TestHmacAuditTrail` if consolidated at M4) locks the invariant that no audit record can ever stamp a wrong tenant_id; preserved verbatim from today's behavior.

**Test invariant added in §F:** a new test `tests/test_strands_tenant_isolation.py` (NEW per Sub-decision G — added in M4 commit) constructs two distinct `data_source` references (mocked), invokes `handle_message` twice in sequence (simulating two requests in one warm container), and asserts the second invocation's `Agent.invoke` saw only the second `data_source` (no leak from the first). The test mocks `Agent` itself; the assertion is at the closure-capture boundary.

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

**Empirical grep counts** (Pass-2 update, post-Pass-1 audit T05 P2 — replaces prose estimates with verifiable counts; the grep can be re-run at any time to validate the migration impact, and the M4 commit's PR description MUST include the freshly-run grep output as evidence of impact):

The exact grep commands and their outputs at design-doc time (run from `claude_architect_lab/`):

```
# Direct llm_client.invoke() call sites in tests
grep -rn 'llm_client\.invoke\b' tests/ | wc -l

# Patches/mocks against llm_client.invoke
grep -rn 'patch.*llm_client.*invoke\|mock.*llm_client.*invoke' tests/ | wc -l

# Tests asserting against deleted helpers (_run_tool_loop / _get_tools_for_call / execute_tool)
grep -rn '_run_tool_loop\|_get_tools_for_call\|execute_tool\b' tests/ | wc -l

# Tests asserting against preserved helpers (must continue to pass after migration)
grep -rn '_max_confidence_seen\|_count_search_calls\|_should_offer_external_search\|_is_event_response\|_collect_search_results' tests/ | wc -l

# Tests asserting against tool functions directly
grep -rln 'determine_procedure\|calculate_deadline\|generate_notice\|search_contract\|search_external_case_law' tests/ | wc -l
```

The M4 commit author MUST run these greps fresh at implementation time and record the actual numbers in the commit message body. The numbers feed directly into the test-rewrite plan: each `llm_client.invoke()` call site needs one mock-rewrite; each `_run_tool_loop`/`_get_tools_for_call`/`execute_tool` site needs one assertion-rewrite (or deletion if the tested behavior is now Strands-internal).

**Tests that mock `llm_client.invoke()` directly:**
- These tests rebuild against the new public interface: `Agent.invoke(...)` mock. The mocking pattern is similar (patch the `Agent` class on `contract_agent.agent` module) but the mock's return-value shape is the Strands `Agent.invoke()` return shape, not the Anthropic-format dict.

**Tests that assert against `_run_tool_loop` / `_get_tools_for_call` / `execute_tool` shape:**
- These tests need rewriting because the targets are deleted in M4. They are replaced with tests that assert against `Agent.invoke(...)` behavior + the tool-filter plugin's dynamic tool list.

**Tests that assert against the message-history walkers + gate predicates (`_max_confidence_seen`, `_should_offer_external_search`, etc.):**
- These are PRESERVED — the helpers stay as module-level functions per sub-decision B. Test imports may need a path update if the helpers move to a sibling module.

**Tests that assert against tool functions directly (`determine_procedure`, `calculate_deadline`, etc.):**
- Unchanged — the tools' internal logic is unchanged; only the dispatch mechanism changes.

**Brand regression wall (DEC-031 + DEC-056) — Pass-2 lock-in (post-Pass-1 audit T06 P3); Pass-3 cite-by-DEC-only correction post-Pass-2 F06 P3 + F06-followup wall fail:**
- The DEC-031 + DEC-056 brand-regression wall test module (the canonical pytest module under `tests/` that enforces the wall — referenced here by DEC number only, NOT by literal filename, because the filename itself contains a DEC-031 banned-token literal that this design doc is forbidden to embed per the rule below) continues to scan every file under `claude_architect_lab/` for the banned-token tuple. The new `contract_agent/telemetry/` and `contract_agent/tools/strands_adapters.py` modules are scanned automatically; no allowlist additions.
- The new `claude_architect_lab/docs/strands-integration/` design docs MUST NOT contain any banned-token literal — references to the wall and the underlying brand surface MUST be by DEC number only. The wall fires on any literal hit in any non-allowlisted path. **This rule explicitly forbids citing the wall test module by its literal filename in any design doc, because the filename itself contains a DEC-031 banned-token literal.** A future engineer searching for the wall test module finds it via `git ls-files tests/ | xargs grep -l 'DEC-031'` or by reading the M4 commit's PR description (which CAN cite the filename literally because PR descriptions are not under wall scan).
- **Discovery pattern clarification (Pass-4, post-Pass-3 audit T03 P3; Pass-5 cwd + multi-result correction, post-Pass-4 audit T04 P2 + T05 P3 + T06 P3):** `git ls-files tests/ | xargs grep -l 'DEC-031'` (run from `claude_architect_lab/` cwd; resolves to the wall test module + 1 tangential match — the engineer identifies the wall by `head -1` looking for `_BANNED_TOKENS`) resolves to the wall test module without citing the literal filename (which would itself trigger the wall). The engineer at M4 follows this idiom to find the file. The cite-by-DEC-only pattern adds a small amount of discovery friction relative to direct filename references; this discovery-pattern command is the standardized resolution path that future engineers should use when navigating from a DEC-031-citing design doc to the underlying test module. The same idiom applies to any other test or module the wall would trigger on if cited by literal filename.
- **Wall integrity assertion (NEW):** the migration commits MUST NOT modify the DEC-031 allowlist count. A new sentinel assertion (a `test_allowlist_count_locked` function added inside the canonical wall test module by DEC-031 designation, OR as a separately-named sibling test module — the engineer at M4 implementation chooses the locus, with the constraint that any sibling file MUST be named with a non-banned-token-literal name such as `tests/test_dec031_allowlist_locked.py`) asserts that the wall's `_ALLOWLIST` length equals 4 (per DEC-031's 4-entry allowlist with written justifications). If a migration-time refactor accidentally adds a 5th entry, the wall test fails and the migration commit is rejected. Any legitimate need to extend the allowlist requires a DEC amendment, not a silent commit.

**New tests added by the migration (per-file lower-bound coverage — Pass-2 update, post-Pass-1 audit T09 P3):**

Each new test file MUST contain at least the lower-bound count below. The M4 PR description MUST tabulate actual counts vs lower bounds; if any file is below the lower bound, the migration is blocked pending a coverage explanation.

| File | Lower bound | Coverage scope |
|---|---|---|
| `tests/test_strands_factory.py` | ≥ 6 tests | design-001: factory branching (bedrock / anthropic / unrecognized-raises); guardrail-env-vars-present + guardrail-env-vars-absent + None-vs-False audit-record state (T10 below); region pinning (literal string at construction) |
| `tests/test_pii_scrubbing_span_processor.py` | ≥ 6 tests | design-003: per-attribute coverage; per-event coverage; failure-mode (scrubber raises); registration-order regression; end-to-end leak test on EN content; end-to-end leak test on **Bulgarian-language content** (Pass-2 addition — T03 P2 + T07 P3) |
| `tests/test_strands_region_pinning.py` | ≥ 4 tests | design-002: bound region attribute matches `eu-central-1`; grep-regression at construction sites; grep-regression at runtime BedrockModel attribute layer (T08 P3); negative test — a deliberate non-eu region in the factory raises a `ValueError` at boot |
| `tests/test_strands_guardrails.py` | ≥ 7 tests | design-005: 5 invariants from sub-decision H + Art.50 disclosure literal-text assertion (T02 P2: contains `"AI-generated"` substring + Bedrock model ID + standardized phrasing) + None-vs-False explicit assertion on `guardrail_status` audit field (T10 P3) |
| `tests/test_killswitch_smoke.py` | ≥ 4 tests | M5 mock-based unit test (sub-decision H.1 6 assertions); negative test — `LLM_PROVIDER=banana` raises ValueError at factory construction (DEC-020 fail-closed; design-001 sub-decision B); audit-record HMAC scope unchanged across provider flip; tenant-isolation invariant preserved across provider flip |
| `tests/test_strands_agent_integration.py` | ≥ 5 tests | M5 end-to-end integration: handle_message smoke; tool-dispatch round-trip; DEC-019 zero-search guard at site (a) AND site (b) both fire; DEC-022 search cap at 4 enforced; DEC-047 5-condition gate fires |
| `tests/test_strands_tenant_isolation.py` (NEW per Sub-decision G) | ≥ 3 tests | sub-decision G test #1: two distinct `data_source` references in sequence — second invocation's Agent saw only second `data_source`; sub-decision G test #2: `tenant_id` and `session_id` thread through to audit-record kwargs without contamination from prior invocation; sub-decision G test #3: closure-captured `data_source` does not survive past `handle_message` return (no module-level reference) |

**Estimated test count after migration:** ~785–810 backend tests (757 baseline + ~30+ new per the lower-bound table above + a few deletions for tests against deleted functions). The pytest invariant remains "all green on every commit"; if any test we don't intentionally touch starts failing, that is a P0 finding.

### Sub-decision H — Killswitch smoke (M5 commit) — mock-based + live-credential

> **Numbering note (Pass-2):** an earlier draft of this design used "Sub-decision G — Killswitch smoke." Pass-2 audit response inserted the new "Sub-decision G — Tenant-isolation invariant" inline after D; the killswitch-smoke section is renumbered to Sub-decision H here. The "Reroll path" section originally numbered as Sub-decision H is renumbered to Sub-decision I.

The killswitch smoke validates the dormant Anthropic SDK fallback that has not been touched since the Bedrock migration (commit `5189334`-era). Two complementary tests cover it:

#### Sub-decision H.1 — Mock-based unit test (always-runs in CI)

`tests/test_killswitch_smoke.py` (NEW) verifies the factory branching + audit record + Art.50 stamp under `LLM_PROVIDER=anthropic` without requiring live API access:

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

Limitation acknowledged (Pass-2 audit response, post-Pass-1 T01 P1): the mock-based test verifies factory branching + the audit-record + Art.50 stamp shape, but it **does not exercise the real Anthropic API surface**. The dormant Anthropic SDK path may carry latent regressions (e.g., a transitive dependency upgrade since `5189334` may have changed `anthropic.Anthropic.messages.create()` signature; the `AnthropicModel` wrapper inside Strands may not call the SDK in the way our config layer expects).

#### Sub-decision H.2 — Live-credential smoke test (Sprint 2 W2 deliverable)

A deployment-time smoke fires after M5 lands in dev, with operator-driven credentials, to exercise the killswitch end-to-end against the real Anthropic API. Procedure:

1. Deploy M5 commit set to dev Lambda environment.
2. Operator flips `LLM_PROVIDER=anthropic` in the dev Lambda's environment-variable configuration via the AWS console.
3. Operator triggers a Lambda warm-up by editing the env var (forces cold-start with new `LLM_PROVIDER` value).
4. Operator invokes the handler with a synthetic-tenant payload (`tenant-synth-alpha` query against the synthetic corpus) via:
   ```
   aws lambda invoke --function-name governium-dev-query-handler \
     --payload file://scripts/synthetic-tenant-payload.json \
     --region eu-central-1 /tmp/response.json
   ```
5. Asserts (operator-validated, NOT automated; results recorded in the test plan PDF or the next session note):
   - `/tmp/response.json` contains a non-empty response body.
   - The response carries the Art.50 stamp with the Anthropic model ID (`claude-opus-4-6` per DEC-037, NOT the `eu.anthropic.claude-opus-4-6-v1` Bedrock-only inference profile).
   - The audit-record DynamoDB row created by the invocation has `model_id` field = Anthropic model ID per DEC-039.
   - The audit record's `hmac` field is non-empty under `v1` per DEC-035.
   - The CloudWatch log stream confirms no Bedrock SDK call was made (look for absence of `bedrock-runtime` in log output).
6. Operator flips `LLM_PROVIDER` back to `bedrock`; confirms next invocation routes to Bedrock again.

This live-credential smoke is **tracked as a candidate T-number** for Sprint 2 W2 implementation. It is gated on:
- M5 commit landed in dev.
- `governium-{env}/anthropic-api-key` Secrets Manager secret provisioned with a working Anthropic API key (per DEC-038's "DO NOT CHANGE" — secret remains in place; key rotation is operator-territory).
- Operator availability for the manual flip-invoke-flip-back ceremony (~10-minute operator-driven smoke, not a CI gate).

Recording: the smoke result lands as an inline narrative in `state/sessions/2026-05-XX-sessionNN.md` (whichever session runs the smoke) with operator-judged GO/NO-GO. A NO-GO triggers a regression-fix follow-up commit before M6 lands.

### Sub-decision I — Reroll path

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
- Bedrock Guardrails wiring becomes a per-request `guardrailConfig` injection at the agent-construction site (per design-005 sub-decision C — call-time, NOT constructor-bound); defense-in-depth gain at minimal cost.
- OTel instrumentation becomes available with PII scrubber as the safety layer.
- Test impact is estimated and bounded; no test count regression expected.
- Reroll path is preserved via DEC-038 killswitch + branch protection.

**Negative:**
- High-blast-radius commit set. M4 is the load-bearing rewrite of `agent.py`; the test rewrite touches dozens of test files. A single bug in M4 affects every conversation turn.
- Cold-start cost increases ~290 ms framework-side (acceptable per spike; re-bench required on real Lambda before locking).
- New dependency surface (Strands + transitive). CVE response process (design-004) is the mitigation.
- Killswitch path has been dormant since the Bedrock migration; M5 smoke test is the first time we exercise it explicitly. If the smoke discovers a regression in the dormant path, it gets fixed pre-migration, not post.
- Audit-record schema gets a new three-state field `guardrail_status` (`"applied_no_intervention"` / `"applied_with_intervention"` / `"not_wired"`) in M6. Backward-compat preserved per design-005 sub-decision D + H; verifier tested under all three states + the missing-field case.
- Test count delta is "few new tests, few deleted tests, many tests rewritten" — net count likely +20 to +30. The risk is in the rewrite quality, not the count.

**Invariants preserved (verbatim, with locus per sub-decision B):**

DEC-019, DEC-020, DEC-022, DEC-023, DEC-024, DEC-025, DEC-034, DEC-035, DEC-037, DEC-038, DEC-039, DEC-041, DEC-043, DEC-046, DEC-047, DEC-048, DEC-050, DEC-059, DEC-060, DEC-062, DEC-064, DEC-065. None weakened. DEC-036 is amended at ADR-001 (not weakened — abstracted).

**Invariants weakened:** DEC-036 (amended per ADR-001, not weakened). Strands `BedrockModel` calls `converse` / `converse_stream` instead of `invoke_model`. The wire-format-parity rationale of the original DEC-036 is replaced by the higher-level Model-interface-parity rationale.

## Alternatives considered

### Module-level Agent singleton with closure-captured `data_source`

What it is: a module-level `_AGENT_SINGLETON: Agent | None = None` initialized lazily on first `handle_message` call; `data_source` closure-captured at construction time; subsequent invocations reuse the same `Agent`.

Why rejected (Pass-2 lock — post-Pass-1 audit S01 P0): under the current shared-Lambda runtime, the closure-captured `data_source` aliases the FIRST tenant's data source for every subsequent invocation. The 290 ms cold-init save is small relative to Bedrock variance and not worth the cross-tenant leak risk. See sub-decision D §"Alternatives considered (and rejected for this design)" R1.

### Module-level Agent singleton with `tenant_id` / `session_id` from `contextvars.ContextVar`

What it is: a module-level Agent singleton with no closure-captured `data_source`; tools read `tenant_id` and `session_id` from a request-scoped `contextvars.ContextVar` set at `handle_message` entry.

Why rejected for this design (sub-decision D R2): viable but adds wiring complexity. Every `@tool` function must read the contextvar; every `handle_message` must set it. Tracked for potential future adoption if cold-init cost ever becomes load-bearing. The rebuild-per-request approach is simpler and the cost delta is negligible.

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

2. **Tool-filter plugin shape — Strands plugin API surface.** Sub-decision B references `Strands tool-filter plugin` for DEC-022 and DEC-047 gate logic. The plugin API in v1.37.0 needs to be verified at implementation time. If the affordance is not present (or named differently), fall back to inline tool-list construction in `_get_agent_instance` (rebuilt per-call per sub-decision D) — already aligned with the rebuild-per-request lock.

3. **`Agent.invoke(...)` exception types — `GuardrailIntervened`, `BedrockTimeout`, etc.** Verify Strands' exception taxonomy at v1.37.0. Sub-decision C's pseudo-code names are placeholders.

4. **Future caching opportunity if cold-init cost grows.** Sub-decision D locks rebuild-per-request (no module-level cache). If real-Lambda cold-init re-bench (sub-decision E) reveals the framework cost is much higher than the spike's 290 ms estimate AND if a regulator-meaningful latency boundary is at risk, revisit the contextvar-based caching pattern (sub-decision D R2). Per-tenant Lambdas (Sprint 1 W2 Day 4) make module-level caching trivially safe in that runtime — at that point the operator can revisit for a one-time cold-init save per container. Not load-bearing for pre-beta exploration.

5. **Cold-start re-bench mechanics — specifics deferred to Sprint 2 W2 or W3.** The spike's bench script (`bench.sh`) is the basis. Re-running on real Lambda requires a deployment + an iteration loop. Operator-judged whether to use the same n=20 or scale up to n=100 for meaningful p99.

6. **Audit-record `guardrail_status` field in DEC-035 verifier compatibility.** Verifier reads `hmac_key_version` and computes HMAC over `content_hmac` scope. The new three-state field does not enter the HMAC scope — verified-compatible with old records that lack the field (verifier may treat missing field as `"not_wired"` for display; HMAC verification path strictly unchanged). Tracked for M6 implementation.

7. **`AnthropicModel` adapter — kwarg surface from current dormant fallback.** Verify at M5 implementation time: `AnthropicModel(api_key=..., model=...)` parity with current `anthropic.Anthropic(api_key=...).messages.create(model=..., ...)` patterns. Maximum-tokens, temperature, system prompt threading — all need to translate cleanly.

8. **Lambda image-size impact.** Strands SDK + transitive deps (~20 MiB working memory per spike §2.4) will increase the container image size. Current image is ~3.9 GB per `state/SYSTEM_STATE.md`. Marginal increase (~10–30 MB) is below noise but tracked for the M1 commit's image-build verification.

9. **`mcp` default-dep import-time cost.** The spike noted `mcp` is imported transitively but unused on the Bedrock path. If a future Strands version makes `mcp` lazy-imported, framework cold-init drops further. If we proactively want to suppress it, options include (a) use `pip install --no-deps strands-agents && pip install <minimal deps>` style installation, (b) submit an upstream PR to lazy-import. Tracked as a perf optimization, not blocking.

10. **Performance lens findings on M4 commit.** When M4 lands and triggers the security carve-out 4-lens audit, the performance-auditor will flag (a) the cold-start cost vs DEC-064 timeout budgets, (b) the rebuild-per-request pattern's per-invocation Agent construction cost, (c) Bedrock latency interaction. The design here pre-empts most concerns; the auditor's findings are the gating signal.

## Test plan

> Per `.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" expectations. This section enumerates the test categories that lock the design at implementation time. Each category cites a file path + assertion shape; the M4 / M5 / M6 PR descriptions populate the actual test counts vs the lower bounds in §Sub-decision F.

### 1. Unit test category

- **`tests/test_strands_factory.py`** — design-001 factory branching + design-002 region pinning + design-005 guardrail env-var presence/absence. Asserts the factory returns the right `Model` subclass per `LLM_PROVIDER`; raises on unrecognized provider; passes `region_name="eu-central-1"` literal to `BedrockModel` constructor.
- **`tests/test_strands_region_pinning.py`** — design-002 grep-regression + runtime BedrockModel attribute readback. Asserts `grep -rn 'BedrockModel(' contract_agent/` finds matches and every match includes `region_name="eu-central-1"` literal.
- **`tests/test_strands_tenant_isolation.py`** — sub-decision G threading invariant. Asserts two distinct `data_source` references in sequence do not cross-contaminate the per-request Agent.
- **`tests/test_pii_scrubbing_span_processor.py`** — design-003 strict-whitelist redaction. Per-attribute coverage + per-event coverage + multilingual leak test + property-style SAFE-key preservation.
- **`tests/test_strands_guardrails.py`** — design-005 call-time `guardrailConfig` injection. Per-request body assertion (env vars present / absent); Art.50 literal-text assertion on guardrail-blocked path; three-state `guardrail_status` audit field; None-vs-False discipline.
- **`tests/test_killswitch_smoke.py`** — design-001 sub-decision H.1 mock-based flip-and-stamp test.

### 2. Integration test category

- **`tests/test_strands_agent_integration.py`** — M5 end-to-end against mocked Strands `Agent`. Exercises `handle_message` from handler entry to response return; asserts DEC-019 site (a) + site (b) both fire; DEC-022 search cap at 4; DEC-047 5-condition gate; audit-record build path.
- **End-to-end span scrubber test (`tests/test_pii_scrubbing_span_processor.py` test #5 + #6)** — boots the OTel telemetry stack with `InMemorySpanExporter`; runs `Agent.invoke` with PII-loaded payload; asserts the captured spans contain no PII content. Test #6 extends to two-layer composition (L1 in-process + simulated L2 in-collector targeted-key deletion).
- **Live-credential killswitch smoke (sub-decision H.2)** — operator-driven Sprint 2 W2 deliverable; deploy M5 to dev, flip `LLM_PROVIDER=anthropic`, invoke, verify Art.50 stamp + audit record reflects Anthropic model ID. Operator-judged GO/NO-GO recorded in next session note.

### 3. Regression test (catches drift / future weakening)

- **DEC-031 + DEC-056 brand-regression wall — allowlist count sentinel** (NEW assertion inside the canonical wall test module by DEC-031 designation — referenced by DEC number only per the cite-by-DEC-only rule in §Sub-decision F's Brand-regression-wall subsection) — asserts the wall's `_ALLOWLIST` length is locked at 4. Any future commit accidentally extending the allowlist fails the test.
- **`tests/test_strands_region_pinning.py` grep-regression** — `grep -rn 'BedrockModel(' contract_agent/` walks every match and asserts every one carries the `region_name="eu-central-1"` literal. A future refactor that adds an unpinnned construction site fails.
- **Brand wall scope** — the canonical wall test module (referenced by DEC-031 designation per the cite-by-DEC-only rule in §Sub-decision F) scans `claude_architect_lab/` for the DEC-031 + DEC-056 banned-token tuple. The new `contract_agent/telemetry/`, `contract_agent/tools/strands_adapters.py`, AND `claude_architect_lab/docs/strands-integration/` paths are scanned automatically; the migration MUST NOT introduce any allowlist additions.
- **Audit-record forward-compat** — the verifier test (`tests/test_audit_record_verifier.py` or its successor — per the Sub-decision G test-naming convention, this may be a new file OR a consolidated test class within an existing module like `tests/test_compliance.py::TestAuditRecordVerifier`) loads pre-migration audit records (without `guardrail_status` field) and asserts the HMAC verification under DEC-035 `v1` key continues to succeed. Locks the schema-evolution invariant.

### 4. Negative test (failure mode)

- **`tests/test_strands_factory.py` negative branch** — `LLM_PROVIDER=banana` (or any unrecognized value) raises `ValueError` at factory construction. Confirms DEC-020 fail-closed posture is upgraded vs the prior implicit-Anthropic-fallback.
- **`tests/test_pii_scrubbing_span_processor.py` failure-mode test** — monkey-patch the redaction logic to raise; assert the span is emptied with `gen_ai.scrubber_failed = True` marker, no exception propagates.
- **`tests/test_strands_guardrails.py` env-vars-empty branch** — env vars set to empty string; assert NO `guardrailConfig` field in the captured `converse_stream` request body; audit record stamps `guardrail_status: "not_wired"`.
- **`tests/test_strands_tenant_isolation.py` cross-request leak attempt (Pass-3 mechanics-disambiguation, post-Pass-2 audit F04 P3):** the test exercises an inverse-assertion pattern. Setup: construct two distinct mocked `data_source` references (`data_source_A`, `data_source_B`) with distinguishable `tenant_id` properties. Bad-pattern emulation: build an Agent factory that closure-captures `data_source_A` ONCE at module load (simulating the rejected R1 singleton posture); invoke `handle_message(..., data_source=data_source_B, ...)` against it. Assertion: the test asserts that the Agent's bound `data_source` reference is `data_source_B` (the per-request one), NOT `data_source_A` (the closure-captured one). Under the bad-pattern emulation this assertion FAILS — and the test wraps the assertion in `pytest.raises(AssertionError)` (or equivalently uses an inverse-assertion idiom) to lock the bad pattern as a failure case. Under the correct rebuild-per-request implementation (sub-decision D), the inner assertion would pass; the inverse-assertion idiom guarantees a failing test if the bad pattern is silently introduced. (Note: this is a runtime-object test, NOT a file-grep test; the grep-regression pattern in the F04 disambiguation note in design-002 test #3 applies to file-based regressions only.) **Note (Pass-4, post-Pass-3 audit F17 / T02 P3):** this test uses the inverse-assertion idiom (`pytest.raises(AssertionError)` wrapping the bad-pattern emulation) to lock against the rejected R1 singleton pattern silently re-entering the codebase. The corresponding POSITIVE test of the correct rebuild-per-request invariant is design-006 §F table → `tests/test_strands_tenant_isolation.py` row → sub-decision G test #1 ("two distinct `data_source` references in sequence — second invocation's Agent saw only second `data_source`") — those two tests together provide bidirectional coverage. The test docstring at the implementation locus (M5 commit) MUST include this rationale verbatim so future engineers reading the test file understand why the assertion is inverted.

### 5. Phase-boundary game-day assertion

At Sprint 2 close (the phase-boundary game day defined in `.claude/rules/orchestration.md` §"Phase-boundary game day"), the full 4-lens audit fires on the M1–M6 commit range as one logical work unit. The assertions:

- **Correctness:** every DEC enumerated in §Sub-decision B preserves verbatim. The M4 commit's `agent.py` rewrite carries comments citing each DEC at its preserved locus.
- **Security:** the killswitch path (DEC-038) has been exercised live in dev (sub-decision H.2 smoke). The Bedrock Guardrails wiring (design-005) is call-time per-request, not constructor-bound. The PII span scrubber (design-003) is registered before any exporter at boot. Tenant isolation (Sub-decision G) is per-request, no closure-captured tenant state.
- **Performance:** real-Lambda re-bench of cold-init + first-invoke wall-clock (sub-decision E) lands within operator-set thresholds. The framework cold-init delta (~290 ms) is consistent with the spike's RIE measurement.
- **Test quality:** the empirical grep counts (sub-decision F) match the actual rewrite scope. The lower-bound test counts per file (sub-decision F) are met. The brand wall is unmodified.

A NO-GO at game day triggers either (a) an iterate-back-to-Pass-N loop on whichever lens flagged, OR (b) a partial revert per the reroll path (sub-decision I). Operator-judged.

## References

- **DEC-019**, **DEC-020**, **DEC-022**, **DEC-023**, **DEC-024**, **DEC-025**, **DEC-034**, **DEC-035**, **DEC-037**, **DEC-038**, **DEC-039**, **DEC-041**, **DEC-043**, **DEC-046**, **DEC-047**, **DEC-048**, **DEC-050**, **DEC-059**, **DEC-060**, **DEC-062**, **DEC-064**, **DEC-065** as cited in §Sub-decision B and §Consequences. Each invariant's source: `regulatory_sources/Governium_WhitePaper_v1_6.md` §3 OR `state/DECISIONS_APPEND.md`.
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
