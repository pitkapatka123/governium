# Design-004 — Strands version-pin discipline + advisory monitoring

**Status:** DRAFT
**Authors:** backend-engineer (drafted 2026-05-03, S19)
**Sprint:** Sprint 2 W1
**Lens calibration:** **1-lens** (correctness only). This is a dependency-management discipline doc. No new IAM scoping, no new auth flow, no new cryptographic primitive choice, no new tenant-isolation primitive. The existing dependency-pinning posture (DEC-029) is preserved verbatim; this design extends it with a Strands-specific monitoring process. Security concerns at implementation commit time (when `strands-agents` lands in `requirements.txt`) attach to that commit, not to this design.

---

## Context

ADR-001's caveat 3 mandates: lock `strands-agents` at v1.37.0 (or operator-confirmed latest stable at first-migration commit time) + GitHub security-advisory monitoring + no auto-upgrade in CI.

Today the dependency-management posture is governed by:

- **DEC-029** (whitepaper §3): `requirements.txt` versions verified via `pip index versions` before pinning. No floating constraints in production dependency files.
- **`requirements.txt`** (current state, `feature/strands-spike` HEAD `c119483`): direct dependencies pinned to exact versions (`==X.Y.Z`).
- **`requirements-auth.txt`**: PyJWT + cryptography only, per DEC-026 standalone-authorizer separation.
- **`requirements-dev.txt`**: dev dependencies (pytest, mocks, etc.).
- **CI/CD pipeline** (per `state/CICD_STATE.md`): SonarCloud + Snyk run on every PR. Snyk covers Python + Node CVE scanning; SonarCloud covers SAST.

Strands at v1.37.0 introduces a new dependency surface that includes (per the spike's §2.4 memory analysis):

- `strands-agents==1.37.0` (the SDK itself)
- `strands-agents-tools==0.5.1` (tools package — independently versioned per the SDK release)
- `opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-instrumentation-threading` (OTel runtime)
- `mcp` (Model Context Protocol — default dep, unused on Bedrock path but transitively imported)
- `pydantic` (transitively via several SDK modules)
- `httpx` (transitively via `mcp` default dep)

This expands the supply-chain surface non-trivially. Each transitive dependency is a CVE channel. The version-pin discipline must address: (a) how the pin is recorded; (b) how upgrades are gated; (c) how CVE advisories are surfaced; (d) how the human responds to a CVE advisory.

## Decision

### Sub-decision A — Pin format

`requirements.txt` gets ONE new line for the SDK and ONE for the tools package:

```
strands-agents==1.37.0
strands-agents-tools==0.5.1
```

Exact equality (`==`), no `~=`, no `>=`, no comma-extras. The SDK transitive dependencies are pinned at install time via the SDK's own dependency declarations (which are themselves pinned). Pip's resolution algorithm resolves the transitive graph deterministically at install; we capture the resolved graph in a separate `requirements-lock.txt` (NEW) generated via `pip-compile` or equivalent. The lock file is committed to the repo and reflects the exact transitive set Lambda will install at container build time.

Update operator note: "v1.37.0 (or operator-confirmed latest stable)" per ADR-001 caveat 3 — the operator confirms the actual version at first-migration commit time. v1.37.0 is the current spike-tested baseline; if a 1.38 has shipped between spike-write and migration-implementation, the operator can choose to bump (and re-run the spike's no-phone-home / cold-start checks against the new version before locking). The decision principle is "pin to what the spike empirically validated," not "pin to whatever was latest at design-doc write time."

### Sub-decision B — `requirements-lock.txt` generation

A new file `claude_architect_lab/requirements-lock.txt` is generated via:

```
pip-compile --output-file requirements-lock.txt requirements.txt
```

(or equivalent — `uv pip compile`, `pdm`, etc.). The lock file captures the full transitive dependency graph with hashes. The Dockerfile installs from `requirements-lock.txt`, not `requirements.txt`, ensuring reproducible builds.

This is a NEW pattern for Governium (the current codebase only pins direct deps in `requirements.txt`). The Strands transitive surface is what motivates the lock-file introduction. The pattern, once adopted, can extend to other dependency surfaces opportunistically — but design-004's scope is "Strands-specific extension"; broader adoption is a separate decision.

### Sub-decision C — GitHub security-advisory subscription

The operator subscribes to security advisories on the upstream Strands repository (`strands-agents/sdk-python`). Steps:

1. Navigate to https://github.com/strands-agents/sdk-python
2. Click "Watch" → "Custom" → enable "Security alerts"

GitHub will email the operator (and/or post to whatever team-notification channel exists at production scale) on any new security advisory filed against the repository.

Snyk (already in the CI pipeline) provides redundant coverage for known CVEs in the dependency tree, including transitive ones. The combination — direct subscription for upstream-filed advisories + Snyk for CVE database coverage — gives two-channel detection.

### Sub-decision D — CVE response process

When a security advisory is filed (either via GitHub watch notification or via Snyk's CI gate failing on a PR):

1. **Assess severity:** read the advisory's CVSS score and affected version range. Versions ≤ v1.37.0 affected? Yes → continue. No → record in change-log; no immediate action.
2. **Assess exploitability in our deployment:** does the affected code path run in the Lambda? (e.g., a CVE in `mcp` — Strands' default dep — does NOT affect us if we never construct `MCPClient` instances. The spike confirmed `mcp` is transitively imported but not active.) If exploitability in our deployment is zero, the response is "monitor for upstream patch; bump when convenient."
3. **For HIGH or CRITICAL CVEs with exploitable code paths:** dispatch a backend-engineer subagent to bump the pinned version. The bump is its own commit on a feature branch with explanation. Re-run the de-risking spike's no-phone-home / cold-start checks against the new version before merging. Pass-2 lens-set escalation applies (per `.claude/rules/orchestration.md` §"Pass-2 lens-set escalation rule") because dependency-bump commits to a security-load-bearing primitive trigger the security carve-out.
4. **For MEDIUM or LOW CVEs:** queue for the next sprint-boundary phase-boundary game day. No emergency response.
5. **Record every CVE response in a changelog file:** `claude_architect_lab/docs/strands-integration/cve-changelog.md` (NEW; created when first CVE fires). Each entry: CVE ID, advisory date, our triage date, our action, our commit SHA. This is the audit trail.

### Sub-decision E — No auto-upgrade in CI

The CI pipeline does NOT include automated dependency-bump tooling (Dependabot, Renovate, etc.) targeting the Strands SDK or its transitive surface. Rationale:

- Auto-bump tools generate a PR per upstream release. Strands is in active development; releases ship every few weeks. Each PR would require operator review (the agent loop is the load-bearing security boundary).
- The CVE response process (sub-decision D) provides the explicit upgrade trigger. Auto-bump for non-CVE upgrades is operator-driven, not tool-driven.
- The de-risking spike validated v1.37.0 specifically; an auto-bump that lands v1.38.0 without re-running the no-phone-home / cold-start checks would silently weaken our empirical posture.

If a future operator decides auto-bump is worth the operational tax, the auto-bump tool's PRs MUST gate on (a) Snyk pass, (b) full pytest pass, (c) a re-run of the spike's no-phone-home check (extracted into `scripts/strands-no-phone-home-check.sh` or equivalent). Without those gates, auto-bump is not safe.

### Sub-decision F — Quarterly forced review (lazy-default backstop) + CI pin-enforcement

To prevent "we never bump until a CVE forces us to" drift, the operator commits to a quarterly review of the pinned Strands version. Each quarter (calendar Q1/Q2/Q3/Q4):

1. Check `pip index versions strands-agents` for releases since the current pin.
2. Read the upstream changelog for those releases.
3. Decide: bump or stay? Document the decision in `cve-changelog.md` with rationale.

This is a lazy-default backstop. It catches the "the pin is fine until it isn't" failure mode where a long-deferred upgrade accumulates a multi-version delta that becomes painful to apply.

**Pin-format enforcement (Pass-2 addition, post-Pass-1 audit T04 P1) — `scripts/check-strands-pin.sh`:**

A new script `scripts/check-strands-pin.sh` (created at M1 commit time alongside the `strands-agents` line addition to `requirements.txt`) enforces the exact-equality pin format. The script:

```
#!/usr/bin/env bash
# scripts/check-strands-pin.sh — fail if strands-agents pin is anything other than ==X.Y.Z
set -euo pipefail
# Anchor the grep to 'strands-agents==' (with ==) to avoid two-line $LINE
# matching strands-agents-tools (which begins with 'strands-agents'). The SDK
# pin and the tools pin are checked separately; this script handles the SDK
# pin only. The bash regex below assumes $LINE is a single line; matching two
# concatenated lines would fail $-anchor evaluation in bash regex semantics.
LINE=$(grep '^strands-agents==' claude_architect_lab/requirements.txt || true)
if [[ -z "$LINE" ]]; then
    echo "ERROR: strands-agents not found in requirements.txt" >&2
    exit 1
fi
if [[ ! "$LINE" =~ ^strands-agents==[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "ERROR: strands-agents pin format violation. Expected '==X.Y.Z'; got '$LINE'" >&2
    echo "DEC-029 + design-004 require exact-equality pin. No '~=', no '>=', no comma-extras." >&2
    exit 1
fi
echo "OK: strands-agents pinned at $LINE"
```

**Discipline note (Pass-3 fix on F01 test-quality):** the `grep` is anchored to `strands-agents==` (with `==`) to avoid false-positives from sibling packages whose names begin with the same prefix (`strands-agents-tools`, future `strands-agents-*` add-ons). Without the `==` anchor, a `requirements.txt` containing both `strands-agents==1.37.0` and `strands-agents-tools==0.5.1` would match BOTH lines, producing a two-line `$LINE` value; the subsequent regex `^strands-agents==[0-9]+\.[0-9]+\.[0-9]+$` would fail because the `$` end-of-string anchor never matches mid-string in bash regex. The SDK pin and tools pin are checked separately — see the `strands-agents-tools` follow-up in §Open questions for whether a sibling check script is added in M1 or deferred.

The script integrates into the build via TWO surfaces:

1. **Pre-commit hook** (`.pre-commit-config.yaml`, cicd-engineer territory at first-migration time) runs the script on every commit that touches `claude_architect_lab/requirements.txt`.
2. **CI step in `.github/workflows/pr.yml`** (cicd-engineer territory at first-migration time) runs the script as a build-failing step on every PR.

**Hash-based reproducibility (Pass-2 addition, post-Pass-1 audit T04 P1) — `pip install --require-hashes`:**

The Dockerfile's `pip install` step uses `pip install --require-hashes -r requirements-lock.txt` to enforce that every transitive dependency installed at build time matches a hash recorded in the lock file. This closes the supply-chain attack class where a malicious mirror serves a tampered package whose hash differs from the published-at-pin-time hash. The lock file is generated with hashes via `pip-compile --generate-hashes`.

**KEV-listed CVE override clause (Pass-2 addition, post-Pass-1 audit S06 P2) — Sub-decision D extension:**

Sub-decision D's CVSS-driven response cadence (HIGH/CRITICAL → emergency bump; MEDIUM/LOW → next sprint) is overridden when ANY of the following independent conditions fire, in which case the response IMMEDIATELY escalates to HIGH/CRITICAL emergency bump regardless of the CVSS base score:

1. **CISA KEV (Known Exploited Vulnerabilities) catalog listing.** If the CVE appears in https://www.cisa.gov/known-exploited-vulnerabilities-catalog, treat as HIGH/CRITICAL. Active exploitation is the load-bearing signal, not the CVSS score (which can lag exploitation evidence by days or weeks).
2. **Active-exploitation note in the upstream advisory.** GitHub security advisories sometimes include free-text notes like "We are aware of in-the-wild exploitation." If present, treat as HIGH/CRITICAL.
3. **Snyk CRITICAL classification overriding CVSS.** Snyk's risk-scoring may classify a CVE as CRITICAL even when the CVSS base score is MEDIUM, based on Snyk's own threat-intelligence overlay. If Snyk says CRITICAL, treat as CRITICAL.

The CVE-changelog entry records which override fired. The override path goes through the same emergency-bump mechanics as a CVSS-HIGH/CRITICAL response (sub-decision D step 3) — operator-driven, dedicated commit, full Pass-2-lens-set audit on the bump commit.

This override exists because the CVSS scoring methodology is known to produce HIGH-impact-LOW-score outliers (e.g., a "low complexity, no privileges, network attack vector" with HIGH impact may score MEDIUM if availability is the only impact pillar exercised — yet KEV-listing means it is being actively exploited). For an SDK on the agent loop's critical path, treating active exploitation as the primary signal is the safer posture.

## Consequences

**Positive:**
- Explicit version pinning + lock file + Snyk + GitHub advisory subscription + CVE response process + quarterly review = defense-in-depth dependency hygiene.
- Reproducible Lambda builds via lock-file. Image hash determinism improves.
- Forward-compat: when Strands ships a new attribute key in `gen_ai.*` semconv (per design-003 Open Question 1), the version-bump review checklist explicitly includes "review new attribute keys for PII content."
- CVE response is documented and rehearsed; not a fire-drill.

**Negative:**
- Operational tax: quarterly reviews + per-CVE triage is non-zero work for the solo founder. Calibrated against the alternative (silent drift to a CVE-vulnerable SDK), the tax is acceptable.
- Lock-file maintenance: `requirements-lock.txt` must be regenerated whenever any pinned dependency is bumped. This is automated via `pip-compile` but the operator must remember to run it.
- Auto-upgrade tooling foregone: the alternative of letting Dependabot file PRs and review them inline has lower per-bump cost but worse safety posture for an SDK that is on the agent loop's critical path. The choice is correct for current scale; revisit at production scale.

**Invariants preserved:**
- DEC-029 (`pip index versions` verification): preserved verbatim. Strands version is verified before pinning.
- General security posture (Snyk, SonarCloud): unchanged. Strands enters the existing CVE-scanning surface.

**Invariants weakened:** none.

## Alternatives considered

### Float Strands at `~=1.37` (allow patch-level upgrades automatically)

What it is: pin `strands-agents~=1.37.0` (compatible release; ~= matches 1.37.x but not 1.38.0).

Why rejected: a patch release is not guaranteed to preserve the empirical properties the spike validated. Strands at v1.37.1 might inadvertently flip the OTel telemetry default behavior (e.g., a "fix" that auto-registers an exporter from env var). The strict pin forces an explicit decision per upgrade.

### Pin only the SDK; let the transitive graph float

What it is: `strands-agents==1.37.0` in requirements.txt; no lock file.

Why rejected: pip's transitive resolution is deterministic only insofar as the upstream package metadata is stable. A transitive dep that drops a constraint between Strands releases would change our actual installed graph. The lock file is the only durable defense.

### Adopt Dependabot or Renovate immediately

What it is: enable auto-bump tooling; review PRs as they file.

Why rejected: see sub-decision E rationale. The agent loop is too load-bearing for tool-driven upgrades without the re-bench gate.

### Skip GitHub advisory subscription; rely on Snyk only

What it is: trust the CI pipeline's Snyk gate to catch every CVE.

Why rejected: Snyk's CVE database is updated on its own cadence. A direct upstream filing (not yet in Snyk's database) is a lead-time advantage. Two-channel detection is cheap and worth the redundancy.

### Pin to a specific git SHA instead of a release tag

What it is: `strands-agents @ git+https://github.com/strands-agents/sdk-python@<sha>`.

Why rejected: bypasses PyPI's package signing + AWS Lambda image-build cache. The release tag (verified via `pip index versions`) is the canonical pin format.

## Open questions

1. **Tool for the lock file: `pip-compile` (from `pip-tools`), `uv pip compile`, `pdm`, or another?** Operator decision at implementation commit. The choice matters less than picking ONE and being consistent. Recommend `pip-compile` (matches the existing `pip` ecosystem; minimal new tooling). Tracked for design-006.

2. **Lock file scope.** The existing `requirements.txt` does not have a lock-file companion. Should design-004 mandate a lock file ONLY for Strands (a `requirements-strands-lock.txt` partial), or for the entire `requirements.txt`? Recommendation: full lock file for `requirements.txt`. Strands enters as a major addition; the cost of generating the lock for the rest is small.

3. **Quarterly review forcing function.** A calendar reminder is operator-discipline, not mechanical. A lightweight enforcement: a CI job that runs monthly, checks `pip index versions strands-agents` against the pinned version, and emits a warning to the build log if there have been releases since the pin. This is low-cost and adds a mechanical signal to the lazy-default backstop. Tracked for cicd-engineer follow-up.

4. **`mcp` default-dep treatment.** The spike noted `mcp` is transitively imported but inactive on the Bedrock path. If a `mcp` CVE fires, our response under sub-decision D step 2 is "exploitability is zero in our deployment, monitor for upstream patch." This is correct AS LONG AS we do not start using MCP-protocol tools in the future. If we do, the assessment changes. Documented.

5. **`strands-agents-tools` package.** This is independently versioned from the SDK. We may not use it (the agent loop's tools are our own). If we do not import from `strands_agents_tools`, the dependency can be omitted from `requirements.txt` entirely. Tracked for design-006: confirm at implementation time whether the migrated `agent.py` imports anything from `strands_agents_tools`.

6. **Sibling pin-check script for `strands-agents-tools`.** `scripts/check-strands-pin.sh` is anchored to `strands-agents==` and validates the SDK pin only. If the migrated `agent.py` does import from `strands_agents_tools` (per Open Question 5), a parallel check is needed: either (a) extend `scripts/check-strands-pin.sh` to also `grep '^strands-agents-tools==' ... ` and apply the same `^strands-agents-tools==[0-9]+\.[0-9]+\.[0-9]+$` regex to that line, OR (b) create a sibling script `scripts/check-strands-tools-pin.sh` mirroring the SDK script's structure. Decision deferred to M1 implementation; if the tools package is dropped per Open Question 5, this question resolves automatically.

## Test plan

> Per `.claude/rules/orchestration.md` §"Design-doc carve-out from trivial-skip" expectations.

### 1. Unit test category

- **`tests/test_strands_pin_format.py`** (NEW, M1 commit) — read `claude_architect_lab/requirements.txt`; assert exactly one line matches the regex `^strands-agents==[0-9]+\.[0-9]+\.[0-9]+$`. Assert exactly one line matches `^strands-agents-tools==[0-9]+\.[0-9]+\.[0-9]+$` (or, if `strands_agents_tools` is unused per design-006, assert the line is ABSENT). Run via pytest; same regex used by `scripts/check-strands-pin.sh`. Lower bound: ≥ 3 tests (strands-agents pin-format, strands-agents-tools pin-format-or-absence, anthropic direct-pin per design-001 S09 P3 reciprocal).
- **`tests/test_anthropic_direct_pin.py`** (NEW, M1 commit) — read `claude_architect_lab/requirements.txt`; assert exactly one line matches `^anthropic==[0-9]+\.[0-9]+\.[0-9]+$`. Locks the design-001 sub-decision C clarification (anthropic stays as direct pin alongside transitive).

### 2. Integration test category

- **`scripts/check-strands-pin.sh`** integrates as a CI step in `.github/workflows/pr.yml` (cicd-engineer territory). Every PR runs the script as a build-failing step. A PR with `strands-agents>=1.37.0` (or any non-exact-equality form) fails CI before merge.
- **`scripts/strands-no-phone-home-check.sh`** (extracted from the spike's bench script) re-runs at every Strands version-bump PR. Asserts the SDK does not initiate any non-AWS `connect()` syscall during `Agent` construction.
- **Lock-file integrity:** the Dockerfile's `pip install --require-hashes -r requirements-lock.txt` step fails the container build if any package's installed hash differs from the lock-file-recorded hash. This catches supply-chain tampering at build time.

### 3. Regression test (catches drift / future weakening)

- **Pin-format regression:** the CI gate (`scripts/check-strands-pin.sh`) blocks any future PR that floats the pin. Documented forward-compat against "operator decides to use ~= for convenience."
- **Anthropic direct-pin regression:** `tests/test_anthropic_direct_pin.py` blocks accidental removal of the `anthropic==` line from `requirements.txt`. The package would still install transitively via Strands, but the direct pin's CVE-channel value would be lost.
- **Quarterly review evidence trail:** `cve-changelog.md` (NEW; created at first CVE response) records every CVE response. A reviewer can audit the changelog and confirm the operator has executed the quarterly review cadence (or surface the lapse if not).
- **KEV override lock-in:** the CVE-changelog entries explicitly note when the KEV / active-exploitation override fired (sub-decision F). A reviewer can confirm the override has been correctly applied to past CVEs.

### 4. Negative test (failure mode)

- A `requirements.txt` modified to `strands-agents>=1.37.0` fails `tests/test_strands_pin_format.py` and `scripts/check-strands-pin.sh` simultaneously. Locks the format under both pytest and CI gate.
- A `requirements-lock.txt` regenerated with stale hashes (an `anthropic` hash that does not match the published-at-pin-time hash) fails the Dockerfile's `pip install --require-hashes` step.
- A future PR that pins `strands-agents` to a version released AFTER the documented pin without re-running the no-phone-home script triggers a CI step from `scripts/strands-no-phone-home-check.sh` (when the script integrates as a CI step on Strands version-bump PRs).

### 5. Phase-boundary game-day assertion

- Sprint 2 close: the lock file (`requirements-lock.txt`) is committed and reflects the actual transitive set installed in dev. Hash-based reproducibility verified (`pip install --require-hashes` succeeds).
- The CI pin-format gate has fired on at least one PR during Sprint 2 (test-driven validation that the gate is not silently bypassed).
- The operator confirms GitHub security advisory subscription on `strands-agents/sdk-python` is active (sub-decision C step 1–2 verified).
- Quarterly review checkpoint: the operator confirms a calendar reminder for Q1/Q2/Q3/Q4 reviews; the lazy-default backstop is operationalized.
- KEV override clause has been onboarded into the operator's runbook (`docs/RUNBOOK.md` or its successor).

## References

- **DEC-029** (whitepaper §3): `pip index versions` verification before pinning. Foundation for this design.
- **ADR-001** (`adr-001-strands-adoption.md`): caveat 3 (Strands version-pin discipline). This design implements it.
- **`design-003-pii-span-scrubbing.md`** §"Sub-decision G — forward-compat": cross-reference for new-attribute-key review at version bumps.
- **`design-006-agent-py-migration.md`**: implementation locus for the `requirements.txt` line + lock-file generation.
- **CI/CD pipeline**: `state/CICD_STATE.md` — Snyk + SonarCloud existing coverage.
- **GitHub advisory subscription**: https://github.com/strands-agents/sdk-python (Watch → Security alerts).
- **Strands de-risking spike** (`claude_architect_lab/docs/spikes/strands-derisking-2026-04-29.md`): the v1.37.0 baseline.
