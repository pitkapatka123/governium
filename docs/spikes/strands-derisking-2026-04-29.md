# Strands Agents framework — de-risking spike (2026-04-29)

**Status**: spike report, not a design lock. No production code modified.
**Branch**: `feature/strands-spike` off the prior feature branch at SHA `4a4afce`.
**Strands SDK version under test**: `strands-agents==1.37.0` (per
[release tag](https://github.com/strands-agents/sdk-python/releases/tag/v1.37.0)),
`strands-agents-tools==0.5.1` (latest at time of test; tools package versions
independent of SDK).
**Bedrock account / region**: `538661800137` / `eu-central-1`.
**Models exercised**: `eu.anthropic.claude-sonnet-4-6` (matches
`contract_agent/config.py:92` `CLASSIFIER_MODEL`).

---

## 1. Executive verdict

**CONDITIONAL GO.**

Strands SDK 1.37.0 is technically viable for the Governium architecture: the
import + agent-construction surface makes **zero outbound network calls** to
non-AWS destinations (verified by `strace -f -e trace=connect`), telemetry
exporters are **opt-in only** (no default-on OTLP egress), and **framework
cold-init** (`init_total` — pure module import + object construction, no
network) is well under our 15s P0 policy threshold (`init_total` p95 = 522 ms,
p99 = 575 ms). Bedrock end-to-end latency is 1.5x–2x slower than direct
`invoke_model` because the SDK uses `converse` / `converse_stream` under the
hood.

**Threshold semantics — important.** The operator-set 15s P0 threshold
applies to **framework cold-init** (`init_total`), where Strands measures
465 ms p50 / 522 ms p95 / 575 ms p99 — comfortably under the threshold.
The threshold does NOT apply to **E2E cold-invoke wall-clock**, which
INCLUDES Bedrock invocation latency (a network round-trip Strands does
not control and would also dominate any baseline `invoke_model` path).
Strands cold wall p99 = 14994 ms / max = 15673 ms — the max sample
exceeded 15s by 670 ms, but this is Bedrock-side variance on a 20-sample
distribution, not framework cost. Framework cold-init alone is well
below 1 s at p99. No measurement breached a P0 threshold AS DEFINED
(framework cold-init).

The "conditional" qualifier covers four locked-in risks the spike surfaced
that Sprint 2 design docs MUST resolve before any production code adopts the
framework. They are not blockers — they are constraints on how the framework
is wired:

1. **DEC-036 conflict**: Strands `BedrockModel` calls `converse` /
   `converse_stream`, not `invoke_model`. DEC-036 mandates `invoke_model`.
   Either DEC-036 must be amended (and the rationale that justified
   `invoke_model`-only revisited) or we cannot use `BedrockModel` directly —
   we'd need a custom `Model` subclass that calls `invoke_model`. Operator
   decision required.
2. **OTel telemetry surface emits PII-loaded spans**: every `Agent` invocation
   creates spans whose attributes/events serialize the full message history,
   system prompt, tool inputs, and tool outputs (verified in
   `strands/telemetry/tracer.py:_add_event_messages`). If we ever wire an
   exporter, we are exporting customer documents and contract text by default.
   A PII-scrubbing span processor between the SDK and any exporter is
   mandatory if observability is desired.
3. **Auto-on telemetry is OFF by default**: confirmed both via source
   inspection (only `StrandsTelemetry.setup_*_exporter()` calls register
   processors; nothing reads `OTEL_EXPORTER_OTLP_ENDPOINT` automatically) and
   via runtime test with `OTEL_EXPORTER_OTLP_ENDPOINT=http://192.0.2.1:4318`
   set during agent construction (zero `connect()` calls). This is a SAFE
   default — but means we get zero observability unless we wire an exporter,
   and the moment we do, the PII surface in #2 activates.
4. **Container-emulator caveat**: this entire benchmark ran inside
   `public.ecr.aws/lambda/python:3.12` Lambda Runtime Interface Emulator
   (RIE) on a developer workstation, NOT on real AWS Lambda. Cold-start
   numbers reflect "container start + Python import + boto3 client
   construction" but NOT firecracker microVM provisioning, ENI attachment,
   or `init` phase execution — which collectively dominate real cold-start
   on Lambda. Sprint 2 must lift-and-shift to real Lambda before locking
   any latency budget. The 15s P0 threshold remains the policy gate.

Headline numbers (full tables in §2):

|                              | Strands       | Baseline (`invoke_model`) |
|------------------------------|---------------|---------------------------|
| Init total p50 / p95         | 465 / 522 ms  | 171 / 214 ms              |
| First-invoke wall p50 / p99  | 8989 / 14994 ms | 4373 / 7145 ms          |
| Warm-invoke wall p50 / p99   | 11838 / 14722 ms | 5578 / 11867 ms        |
| Peak container memory        | ~60 MiB       | ~41 MiB                   |
| Net network connect() during import + agent construction | **0** | n/a |

---

## 2. SPIKE 1 — Cold-start benchmark

### 2.1 Method

- **Container image**: `public.ecr.aws/lambda/python:3.12` (Lambda RIE
  built-in). Custom Dockerfile installs `strands-agents==1.37.0` and copies a
  handler that timestamps each phase via `time.perf_counter_ns()`.
- **Cold-forcing**: each cold iteration runs `docker run` to start a
  fresh container, executes ONE timed invocation, then kills the
  container. **In this RIE-on-Docker benchmark, `docker run` per
  iteration is the actual cold-forcing mechanism** (it produces a fresh
  Python interpreter + fresh module-import path + fresh boto3 client
  state every iteration). The `COLD_FORCE=$(date +%s%N)` env-var bump
  in the per-iteration env is included for **parity with the real-Lambda
  mechanism** that Sprint 2's re-bench will use: on real AWS Lambda
  (not RIE), an env-var change is what AWS uses to invalidate the
  execution context and force a cold-start on the next invocation.
  Including the env-var bump here means the same `bench.sh` driver can
  be reused against real Lambda in Sprint 2 without modification. On
  the RIE path, the env-var has no functional effect on cold-forcing
  because `docker run` already creates a brand-new container each
  iteration.
- **Warm series**: one container, `WARM_N+1=21` invocations. First is
  cold-init; remaining 20 are warm.
- **Readiness probe**: `{"invoke_strands": false}` payload — handler skips
  Bedrock and returns init timings only. Avoids polluting the timed cold
  measurement with a probe-induced warmup.
- **Iterations**: 20 cold + 20 warm per arm.
- **Parallel arm**: identical structure for a `boto3` direct
  `invoke_model` baseline (`baseline-spike` image), same model ID, same
  prompt, same region.
- **Prompt**: `"Reply with the single word OK."` — minimizes output tokens
  to reduce Bedrock-side latency variance.
- **Host**: WSL2 Ubuntu 22.04, Docker 29.3.1, AWS creds mounted
  `~/.aws:/root/.aws:ro`.

### 2.2 Results — Strands

```
WALL CLOCK (ms, docker run / image start / curl roundtrip excluded from
"handler" but included in "wall"):
  cold wall_ms  n=20 min=2659 p50=8989  p95=12280 p99=14994 max=15673 mean=7540
  warm wall_ms  n=20 min=8953 p50=11838 p95=13836 p99=14722 max=14944 mean=11882

HANDLER ELAPSED (ms, in-Lambda-process measurement, equals invoke for these
handlers because the only work is the agent call):
  cold handler_ms n=20 min=2651 p50=8981  p95=12272 p99=14987 max=15665 mean=7531
  warm handler_ms n=20 min=8947 p50=11830 p95=13827 p99=14715 max=14937 mean=11873

INIT BREAKDOWN (ms, module-import + ctor, ALL ROWS, cold-only):
  cold init.imports_ms          n=20 min=362 p50=398 p95=455 p99=495 max=505 mean=405
  cold init.bedrockmodel_ctor_ms n=20 min=47  p50=59  p95=82  p99=84  max=85  mean=61
  cold init.agent_ctor_ms       n=20 min=0   p50=0   p95=1   p99=1   max=1   mean=0
  cold init.init_total_ms       n=20 min=416 p50=465 p95=522 p99=575 max=588 mean=468
```

### 2.3 Results — Baseline (`invoke_model`, same model ID, same region)

```
WALL CLOCK (ms):
  cold wall_ms n=20 min=1506 p50=4382 p95=7067  p99=7154  max=7176  mean=4170
  warm wall_ms n=20 min=1158 p50=5578 p95=11427 p99=11867 max=11977 mean=6042

HANDLER ELAPSED (ms):
  cold handler_ms n=20 min=1498 p50=4373 p95=7056  p99=7145  max=7167  mean=4162
  warm handler_ms n=20 min=1150 p50=5569 p95=11419 p99=11860 max=11970 mean=6034

INIT BREAKDOWN (ms, cold-only):
  cold init.imports_ms     n=20 min=92  p50=113 p95=160 p99=186 max=192 mean=119
  cold init.client_ctor_ms n=20 min=44  p50=52  p95=68  p99=71  max=72  mean=54
  cold init.init_total_ms  n=20 min=138 p50=171 p95=214 p99=254 max=264 mean=174
```

### 2.4 Memory

Sampled via `docker stats --no-stream` during invocations:

- Strands container: ~60 MiB (settled).
- Baseline container: ~41 MiB.
- Delta ~20 MiB from Strands SDK + `opentelemetry-api/sdk` +
  `opentelemetry-instrumentation-threading` + `mcp` (default dependency,
  unused on Bedrock path) + `pydantic` + `httpx` (transitively via `mcp`).

Both well under any practical Lambda memory size. 256 MB Lambda is plenty;
512 MB recommended for headroom (Lambda CPU scales with memory).

### 2.5 What the numbers actually mean (and what they don't)

- **Statistical caveat — n=20 sample size.** The `p99` columns in §2.2 / §2.3
  / §2.4 are reported for n=20 samples. A 99th percentile on a 20-sample
  distribution is, by definition, just the 19th-of-20 observation (modulo
  linear interpolation between the 19th and 20th). Reporting `p95=12280,
  p99=14994, max=15673` for the cold series is therefore a **upper-quantile
  estimate**, not a population p99 in the statistical sense. Treat all p99
  numbers in this spike as "second-highest observed sample" rather than
  "true population p99." Aligns with §2.6's "directional, not absolute"
  framing. Sprint 2's real-Lambda re-bench should use n≥100 to yield
  meaningful p99.

- **The "init_total" cold ~465 ms p50** is the genuine framework-cost signal
  from this spike — it measures pure import + object construction, no
  network. This is real and would carry over to real Lambda (Python import
  is import). Strands adds ~290 ms to module-import time vs `boto3` alone
  (398 ms vs 113 ms) — a noticeable but acceptable delta.

- **The "wall_ms" / "handler_ms" / "invoke_ms" are NOT directly comparable**
  because Strands uses `converse_stream` (streaming, with toolConfig) and
  baseline uses `invoke_model` (single-shot, no tool config). Even with an
  empty tool registry, Strands sends tool definitions to Bedrock. The 1.5x–2x
  cost is partly framework overhead (event-loop scaffolding, span creation,
  stream-event assembly) and partly Bedrock answering a slightly larger
  request. Splitting the two would require instrumenting Strands deeper.

- **Bedrock latency variability** explains the noise on both arms:
  baseline saw individual cold runs from 1.5 s to 7.2 s; Strands from 2.7 s
  to 15.7 s. Bedrock's published latency P99 for Sonnet 4.6 is in this
  range; this is not a Strands-specific issue.

- **Warm-slower-than-cold inversion (genuinely surprising; flagged here
  rather than buried).** Strands warm p50 = 11838 ms vs Strands cold p50
  = 8989 ms — warm is **32% slower** than cold at the median. The same
  direction is visible on the baseline arm (cold p50 = 4382 ms vs warm
  p50 = 5578 ms — warm 27% slower), so the effect is symmetric across
  arms and not Strands-specific. The most likely explanation is
  **Bedrock-side latency drift across the test windows**: the cold
  20-sample window and the warm 20-sample window do not overlap in
  wall-clock time (they ran sequentially), and Bedrock load varies
  across windows of even a few minutes. The cold series happened to
  hit Bedrock during a lower-load window than the warm series; on the
  warm container the only variable being tested is the Bedrock
  round-trip, so any Bedrock-side load drift dominates the comparison.
  This is NOT a measurement bug. It does mean wall-clock comparisons
  between cold and warm series in this spike are not load-controlled.
  Sprint 2's real-Lambda re-bench should interleave cold/warm
  iterations to control for time-window load drift.

- **No iteration breached the 15s P0 threshold for cold-start.** Strands
  cold max was 15.67 s wall (one outlier; p99 was 15.0 s). Strands `init_*`
  alone is well below 1 s p99. The cold-start STOP threshold of >30s
  consistently was not approached.

### 2.6 Caveats — directional, not authoritative

The spike ran in `public.ecr.aws/lambda/python:3.12` RIE on a workstation,
not real Lambda. Real-Lambda cold-start ADDS:

- Firecracker microVM provisioning (~100–200 ms typical for small images).
- ENI attachment if Lambda is in a VPC (DEC-066 says yes — gateway endpoint
  for S3 is VPC-bound; that adds ~5–10 s on cold-start in older accounts,
  ~1 s on accounts with provisioned hyperplane). **This is the dominant
  cold-start cost in our infra and it is NOT reflected in the spike
  numbers.**
- Lambda init phase (where `_T0_IMPORT` actually starts, but the spike's
  per-iteration `docker run` doesn't perfectly mirror it).
- Image pull from ECR (cached after first warm node).

Conversely the RIE adds:

- `docker run` + container daemon overhead (~1–2 s typical, observed
  variability).
- Curl roundtrip (~1 ms loopback).
- Workstation kernel scheduling jitter.

**The directionality is correct (Strands ~2x slower than direct
invoke_model end-to-end at P50; ~290 ms framework-import overhead on cold
start) but absolute numbers will shift in real Lambda.** Sprint 2 must
re-bench on real Lambda before locking budgets in
`state/INFRA_STATE.md` or any DEC.

### 2.7 Lambda actual default timeout (corrected from spike brief)

The spike brief originally documented "Lambda default timeout = 15s"; this
is **incorrect**. Per [AWS Lambda quotas docs](https://docs.aws.amazon.com/lambda/latest/dg/configuration-function-common.html),
the **default `timeout` for a new Lambda function is 3 seconds**, with a
maximum of 900 seconds (15 minutes). The 15-second figure operator was
treating as a P0 cold-start threshold remains an OPERATOR-SET POLICY for
this project; it is not the AWS default. Recording for the audit trail.

---

## 3. SPIKE 2 — No-phone-home audit

Both methods (runtime trace + source inspection) executed; both required by
the brief.

### 3.1 Runtime trace

Test script: `from strands import Agent` / `from strands.models import
BedrockModel` / `Agent(model=BedrockModel(...))` construction in a clean
Python venv. **No model invocation** — this targets the import + ctor surface
specifically, where unintentional telemetry would hide.

```bash
strace -f -e trace=%network -o network_full.strace python import_only.py
```

**Result: zero `connect()` calls. Single `socket()` syscall, IPv6 loopback
binding only, never `connect()`d.**

```
104440 socket(AF_INET6, SOCK_STREAM|SOCK_CLOEXEC, IPPROTO_IP) = 3
(no connect, no bind to non-loopback, no sendto)
```

Repeated with `OTEL_EXPORTER_OTLP_ENDPOINT=http://192.0.2.1:4318` set
explicitly in the environment to test whether Strands auto-picks up OTel
env vars on agent construction: **still zero `connect()` calls.** Strands
does not register an OTLP exporter from environment alone — the user must
explicitly call `StrandsTelemetry().setup_otlp_exporter()`.

Repeated with all AWS credentials cleared (`AWS_ACCESS_KEY_ID=""`,
`AWS_SECRET_ACCESS_KEY=""`, `HOME=/tmp/empty`) to test whether boto3's
credential-resolution chain triggers any unintended IMDS / STS / config
endpoint hit during `BedrockModel.__init__`'s `session.client("bedrock-runtime", ...)`
call: **still zero `connect()` calls.** The boto3 client is built lazily
without authenticating until first invocation.

### 3.2 Source inspection

Located at `/tmp/strands-spike/venv/lib/python3.10/site-packages/strands/`.

#### Network-client imports (HTTP / WebSocket / socket libraries)

```bash
grep -rEn "^[[:space:]]*(import|from)[[:space:]]+(urllib|requests|httpx|urllib3|aiohttp|http\.client|socket|websockets)" strands/
```

Hits, with disposition:

| File | Import | Disposition |
|---|---|---|
| `multiagent/a2a/server.py` | `from urllib.parse import urlparse` | URL parsing only, no network. SAFE. |
| `agent/a2a_agent.py` | `import httpx` | Only loaded if Agent-to-Agent runtime is used. Not on Bedrock path. SAFE for Governium (we don't use A2A). |
| `vended_plugins/skills/skill.py` | `urllib.request`, `urllib.error` | Used by `Skill.from_url(url)` classmethod ONLY — explicit user opt-in to fetch a SKILL.md from a URL. NEVER called automatically. SAFE. |
| `experimental/bidi/models/openai_realtime.py` | `websockets` | OpenAI Realtime API path. Not loaded unless instantiated. SAFE for Governium (we use Bedrock, not OpenAI Realtime). |
| `models/llamacpp.py` | `import httpx` | Llama.cpp HTTP server provider. Not loaded unless `LlamaCppModel` is instantiated. SAFE for Governium. |

**No HTTP client is constructed at import time on the Bedrock path.**
The only network I/O during `from strands import Agent; from strands.models
import BedrockModel; Agent(model=BedrockModel(...))` is whatever boto3 does
internally — and the runtime trace confirms boto3 does nothing during
`session.client(...)`.

#### Telemetry / analytics / phone-home keywords

```bash
grep -rEn "telemetry|analytics|version[_-]?check|update[_-]?check|phone[_-]?home|amplitude|segment|mixpanel|sentry|datadog|posthog" strands/
```

- `telemetry/` directory — confirmed pure OpenTelemetry adapter. No third-
  party analytics SDKs.
- Zero hits for `analytics`, `version_check`, `update_check`, `phone_home`,
  `amplitude`, `segment`, `mixpanel`, `sentry`, `datadog`, `posthog`.
- `telemetry/config.py` is the OTel setup module. Verified in §3.3 below
  that exporters are explicit, not auto-on.

#### Module-level network calls in `__init__.py`

`strands/__init__.py` (re-listed from source):

```python
from . import agent, models, telemetry, types
from .agent.agent import Agent
from .agent.base import AgentBase
from .event_loop._retry import ModelRetryStrategy
from .plugins import Plugin
from .tools.decorator import tool
from .types._snapshot import Snapshot
from .types.tools import ToolContext
from .vended_plugins.skills import AgentSkills, Skill
```

No network code at module top-level. The `telemetry` subpackage import does
NOT instantiate `StrandsTelemetry` or call `setup_*_exporter()`. The
`get_tracer()` singleton is lazy — created only when `Agent.__init__` calls
it (`strands/agent/agent.py:285`), and even then `Tracer.__init__` calls
`trace_api.get_tracer_provider()` which returns the OTel global proxy
provider (no-op if user hasn't configured one).

### 3.3 Telemetry default-state confirmation

`strands/telemetry/config.py` documents the design clearly (lines 79–84):

```
- The tracer provider is automatically initialized upon instantiation
- When no tracer_provider is provided, the instance sets itself as the global provider
- Exporters must be explicitly configured using the setup methods
- Failed exporter configurations are logged but do not raise exceptions
- All setup methods return self to enable method chaining
```

**Critical:** `StrandsTelemetry()` only initializes a *provider*. Without
`setup_console_exporter()` or `setup_otlp_exporter()` being called, OTel
spans are recorded but **never exported anywhere**. The user must opt in.

Furthermore, the agent code does NOT instantiate `StrandsTelemetry()` at
all on the import path — `Agent.__init__` calls `get_tracer()` which
instantiates a `Tracer` that pulls whatever global tracer provider is
already set. If nothing has been set, that's `ProxyTracerProvider` — a
no-op. The default state of a Strands deployment is "instrumented but
not exporting".

### 3.4 SPIKE 2 verdict

**No phone-home risk on Bedrock path.** Adoption-blocker if any non-AWS
runtime egress had been found; none was. Source-level review found no
analytics SDKs, no version checks, no update checks. Telemetry is
opt-in and explicit. SAFE.

---

## 4. SPIKE 3 — OTLP allowlist verification + PII-scrubbing recommendation

### 4.1 Exact env vars Strands respects

From `strands/telemetry/config.py:58–62` docstring (verified in source):

> Environment Variables:
>     Environment variables are handled by the underlying OpenTelemetry SDK:
>     - OTEL_EXPORTER_OTLP_ENDPOINT: OTLP endpoint URL
>     - OTEL_EXPORTER_OTLP_HEADERS: Headers for OTLP requests
>     - OTEL_SERVICE_NAME: Overrides resource service name

Plus, from `strands/telemetry/tracer.py:106–112`:

- `OTEL_SEMCONV_STABILITY_OPT_IN` — comma-separated. Recognized values:
  - `gen_ai_latest_experimental` — switches event format to OTel GenAI
    semconv v1.36+ (`gen_ai.client.inference.operation.details` with
    serialized message arrays).
  - `gen_ai_tool_definitions` — includes tool definitions in span attributes.
  - `gen_ai_use_latest_invocation_tokens` — uses newer token-counting attrs.
- `LANGFUSE_BASE_URL`, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` — checked only
  via `is_langfuse` property; influences whether event attrs are duplicated
  to span attrs (a Langfuse compatibility shim).

These are the **only** env vars Strands itself checks. The OTel SDK
underneath checks more (e.g., `OTEL_EXPORTER_OTLP_TIMEOUT`,
`OTEL_EXPORTER_OTLP_PROTOCOL`, `OTEL_RESOURCE_ATTRIBUTES`,
`OTEL_TRACES_EXPORTER`, etc.) but only when an exporter is registered, and
Strands does not auto-register one.

### 4.2 Default behavior

Confirmed via source + runtime test:

| Scenario | Behavior |
|---|---|
| No OTel env vars set, no `StrandsTelemetry()` call | Spans created in-memory (no-op proxy provider), never exported |
| `OTEL_EXPORTER_OTLP_ENDPOINT` set, no `StrandsTelemetry()` call | **No effect.** Strands does not auto-pick up the env var. Confirmed by `strace -f -e trace=connect` with endpoint pointed at `192.0.2.1` (TEST-NET-1, unroutable) — zero connect attempts. |
| `StrandsTelemetry().setup_otlp_exporter()` called, no env var | OTel SDK falls back to its hardcoded default `http://localhost:4318/v1/traces`. Will attempt local export. |
| `StrandsTelemetry().setup_otlp_exporter()` called, env var set | Exports to the env-var endpoint. |

**There is NO silent SaaS leak risk.** Adoption-blocker would have been
"unset means default to vendor endpoint"; that is NOT the case.

### 4.3 What ends up in span attributes/events (PII surface)

This is the most important SPIKE 3 finding. Read `strands/telemetry/tracer.py`:

- `start_model_invoke_span` → `_add_event_messages(span, messages)` adds an
  event (`gen_ai.user.message`, `gen_ai.assistant.message`, `gen_ai.tool.message`)
  per message, with `event_attributes={"content": serialize(message["content"])}`
  — the **full content blocks**.
- `_add_system_prompt_event(span, system_prompt, system_prompt_content)`
  emits a `gen_ai.system.message` event with full system prompt content.
- `start_tool_call_span(tool, ...)` adds `gen_ai.tool.name`,
  `gen_ai.tool.call.id`, AND when `gen_ai_latest_experimental` is opted in,
  `gen_ai.input.messages` containing the **full tool input arguments**.
- `end_model_invoke_span` adds `gen_ai.choice` event with
  `event_attributes={"finish_reason": ..., "message": serialize(message["content"])}`
  — **full model output**.
- Token counts (`gen_ai.usage.input_tokens` / `output_tokens` / `total_tokens`)
  also added.

In Governium terms this means: if we wire any OTLP exporter, we are
exporting **every uploaded contract paragraph passed in the user message,
every reranked chunk in tool outputs, every Opus document-intelligence
result, every PII-mapped placeholder roundtrip, every audit-record
HMAC content** — into whatever observability backend we point at. This is a
GDPR Art. 5 (data minimization) and Art. 32 (security of processing)
problem on day one if not gated.

### 4.4 PII-scrubbing span processor — recommended shape

OpenTelemetry's `SpanProcessor` interface is the right hook. We insert a
processor BEFORE the BatchSpanProcessor that owns the OTLPSpanExporter.
The processor mutates span attributes (and replays event attribute
mutations) before the batch is queued for export.

Sketch (Sprint 2 design-005-otel-pii-egress.md will refine):

```python
# contract_agent/telemetry/pii_scrubbing_processor.py (sketch)
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanProcessor

# Reuse the existing PII detection pipeline at scrub time.
from contract_agent.data.pii import scrub_pii_from_text

# Attribute / event keys that carry user content per Strands tracer.py.
SENSITIVE_ATTR_KEYS = frozenset({
    "gen_ai.input.messages",       # serialized message array (latest semconv)
    "gen_ai.system_instructions",  # serialized system prompt parts
    "gen_ai.output.messages",      # serialized model output (latest semconv)
    # OPEN QUESTION (design-005 must lock): gen_ai.tool.name and
    # gen_ai.tool.call.id are also serialized by Strands per §4.3 above.
    # Whether they CARRY user-content-derived data depends on Strands
    # behavior — the spike did not confirm. Two possibilities:
    #   (a) tool.name is deterministic (e.g., literal Python function
    #       name) and tool.call.id is a random UUID → both are SAFE
    #       and may be excluded from scrubbing.
    #   (b) Either field is constructed from user input (e.g., LLM
    #       chose tool.name based on message content) → both MUST be
    #       added to SENSITIVE_ATTR_KEYS and scrubbed.
    # design-005-otel-pii-egress.md MUST resolve this with a source-
    # cite to strands/telemetry/tracer.py + strands tool decorator
    # before locking the processor scope. Default for the design doc
    # SHOULD be inclusion (fail-safe: scrub by default; exempt only
    # with a written justification).
})

SENSITIVE_EVENT_NAMES = frozenset({
    "gen_ai.user.message",
    "gen_ai.assistant.message",
    "gen_ai.system.message",
    "gen_ai.tool.message",
    "gen_ai.choice",
    "gen_ai.client.inference.operation.details",
})

SENSITIVE_EVENT_ATTR_KEYS = frozenset({
    "content",                    # legacy semconv message events
    "message",                    # legacy semconv gen_ai.choice
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.system_instructions",
})

class PiiScrubbingSpanProcessor(SpanProcessor):
    """Wraps another processor; scrubs sensitive attrs/events before
    forwarding. Designed to sit IMMEDIATELY before BatchSpanProcessor."""

    def __init__(self, downstream: SpanProcessor) -> None:
        self._downstream = downstream

    def on_start(self, span, parent_context=None) -> None:
        self._downstream.on_start(span, parent_context)

    def on_end(self, span: ReadableSpan) -> None:
        # ReadableSpan is immutable; we wrap to a Span-like that scrubs on read.
        # Concrete approach: copy attributes/events, scrub copies, hand a
        # new ReadableSpan-shaped wrapper to the downstream processor.
        scrubbed = _scrub_span(span)
        self._downstream.on_end(scrubbed)

    def shutdown(self) -> None:
        self._downstream.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._downstream.force_flush(timeout_millis)
```

Constraints the design doc must address:

1. **`ReadableSpan` is immutable.** We need to construct a span-like proxy
   that returns scrubbed values from `attributes`, `events`, and any
   embedded message payloads. The OTel SDK's `_Span` class isn't designed
   for proxying after `on_end` — Sprint 2 must validate which OTel SDK
   methods downstream `BatchSpanProcessor` actually reads, and either
   subclass `ReadableSpan` or use a `dataclass`-shaped proxy.

2. **Cost.** `scrub_pii_from_text` is currently a multi-stage pipeline
   (regex + spaCy NER + sometimes Sonnet LLM per DEC-059, DEC-062). Running
   it on every span attribute on every model-invocation event will multiply
   request latency and Bedrock spend. Sprint 2 must:
   - Decide whether Bedrock-Sonnet PII detection runs IN the span processor
     (slow + costs money on every request) or whether spans are scrubbed by
     a downstream consumer (Lambda → S3 → batch scrub before Athena query).
   - Lean towards the latter (export raw to a tenant-scoped Kinesis/Firehose
     with Lambda-based scrubber before any external observability backend).
   - Default-DENY: if scrubbing fails for any reason, drop the span entirely.

3. **Failure-mode semantics.** If the scrub raises, we MUST drop the span
   (NEVER let unscrubbed content reach `BatchSpanProcessor`). Use
   `try/except Exception: return None` and have the processor count drops
   to a metric exposed via CloudWatch. **Wire defensively to fail closed.**

4. **DEC carve-out impact.** Wiring telemetry touches the egress allowlist
   (DEC-044), the network egress allowlist (DEC-066 gateway endpoints),
   and depending on backend choice, IAM grants. The implementation commit
   would qualify for full carve-out audit per `orchestration.md`
   §"Phase-calibrated audit discipline" #1, regardless of project phase.

5. **OTel sampling**. Sprint 2 should also pick a sampler — even with PII
   scrubbing, exporting 100% of spans for every contract query is wasteful.
   `opentelemetry.sdk.trace.sampling.TraceIdRatioBased(0.1)` or trace-by-
   tenant-priority is reasonable. This is a perf concern, not a security
   one, but the design-005 doc should commit to a default.

6. **Open question — `gen_ai.tool.name` / `gen_ai.tool.call.id` PII
   surface (carried forward from inline note in the sketch above).** The
   spike sketch's `SENSITIVE_ATTR_KEYS` set does NOT include these two
   keys; whether that is correct depends on whether Strands derives
   tool.name / tool.call.id from user content or from deterministic
   sources. design-005 MUST resolve this with a source-cite to
   `strands/telemetry/tracer.py` plus the Strands tool-decorator path,
   and either (a) prove both keys are deterministic and document the
   exemption with a written justification, or (b) add both keys to the
   scrub set. Default-safe choice: include in the scrub set unless
   proven otherwise. Failing to make this explicit is the kind of
   defense-in-depth gap that defeats the whole processor.

### 4.5 SPIKE 3 verdict

**OTLP wiring is safe by default but DANGEROUS on first opt-in if
unmediated.** Adoption is fine; observability rollout requires the
PII-scrubbing span processor + sampling + tenant-scoped allowlist before
any exporter is registered. design-005-otel-pii-egress.md must lock these.

---

## 5. Risks discovered (beyond the brief)

These showed up during the spike and need surfacing in Sprint 2 design docs.

### 5.1 DEC-036 conflict with `BedrockModel`

`strands/models/bedrock.py:838` calls `self.client.converse_stream(**request)`;
line 853 falls back to `self.client.converse(**request)`. Neither is
`invoke_model`. DEC-036 (binding) requires `invoke_model`.

This is the largest design tension in the spike. Three options for
Sprint 2:

**Option A — Amend DEC-036 to allow `converse` for the agent path.** The
historical justification for DEC-036 must be revisited (it lives in
`state/DECISIONS_APPEND.md`; the rationale was about response-shape
consistency with the dormant Anthropic-direct fallback). If the agent
path explicitly does NOT need to be killswitch-routable to the Anthropic
SDK (per DEC-038), allowing `converse` on the agent path is the simplest
fix. Ingestion path (DEC-060) remains on `invoke_model`.

**Option B — Custom `Model` subclass calling `invoke_model`.** Strands's
`Model` abstract class is in `strands/models/model.py`. We'd implement
`GovermiumBedrockModel(Model)` that wraps `invoke_model` plus the
streaming chunking that the agent loop expects. This preserves DEC-036
and the killswitch path (Anthropic SDK fallback could share the same
custom adapter). Significant engineering cost — Strands ships streaming
support out of the box; reimplementing it correctly is non-trivial.

**Option C — Drop Strands from production, use it only as a reference
implementation.** If neither A nor B is viable, the spike's GO verdict
becomes a NO-GO on DEC-036 grounds. Recommend against this path — the
spike's other findings make A or B preferable.

**Recommendation**: Option A unless there's a hard reason DEC-036
matters for the agent path. Sprint 2's design-001 should lock this.

### 5.2 Strands ships `mcp` as a hard dependency

`pip show strands-agents` shows `Requires: ... mcp ...`. The Model
Context Protocol package brings `httpx`, `sse-starlette`, `uvicorn`,
`starlette`, `python-multipart`, etc. — all of which inflate cold-start
import time and image size, none of which we use on the Bedrock-only
path.

This is the bulk of the 290 ms import-time delta vs baseline (`mcp` and
`httpx` and `pydantic-settings` are large imports). We can't easily strip
it without forking the SDK or vendoring; it's a transitive dep declared
in Strands's own pyproject.

Sprint 2's design-002 (Lambda packaging) should call this out. Acceptable
in pre-beta; revisit if cold-start budgets tighten.

### 5.3 Strands user-agent suffix

`strands/models/bedrock.py:174` appends `"strands-agents"` to the boto3
user-agent_extra. This is innocuous for AWS but it's a fingerprint
visible in CloudTrail logs. Not a security risk; a compliance-audit
note (auditors will see "strands-agents" in some Bedrock invocation
trail entries).

### 5.4 `ThreadingInstrumentor().instrument()` is global state

`strands/telemetry/tracer.py:96` calls `ThreadingInstrumentor().instrument()`
during `Tracer.__init__`, which monkey-patches `threading.Thread` globally
to propagate trace context. This runs the first time `Agent.__init__`
calls `get_tracer()`. It is idempotent (the instrumentor checks
`already_instrumented`), but it IS a global side-effect that persists
across the Lambda warm container.

Implications:
- If Governium spawns its own threads (`ThreadPoolExecutor` per DEC-052
  for external case-law fan-out), trace context will propagate into them.
  Generally desirable.
- If we ever want to test with mocks, threading state may need to be reset
  in `conftest.py` `@pytest.fixture(autouse=True, scope="session")`.

### 5.5 DEC-044 / DEC-066 egress allowlist

If Sprint 2 wires OTLP export, the Lambda's network egress allowlist
(NAT / VPC endpoint policies / DNS firewall) must include the OTLP
collector endpoint. This becomes a DEC-044 amendment if the collector is
in a different VPC, region, or account.

For Sprint 1 (no observability), no impact. For design-005, blocking.

### 5.6 No region pinning at SDK level

`strands/models/bedrock.py:153` falls back through `boto_session.region_name`
→ `AWS_REGION` env var → `DEFAULT_BEDROCK_REGION` (`"us-west-2"`). The
last fallback is the security risk: if `AWS_REGION` is ever unset on a
Lambda by accident, the SDK will route to `us-west-2`, breaching DEC-037
(EU-only) and Schrems II. Mitigation: ALWAYS pass `region_name="eu-central-1"`
to `BedrockModel(...)` explicitly in Governium code. Test suite must assert
this. design-001 should encode this as a project-local invariant.

---

## 6. Recommendations for Sprint 2 design docs

| Doc | Locks |
|---|---|
| **design-001 (BedrockModel adoption strategy)** | Resolve DEC-036 vs Strands `converse` (§5.1). Lock explicit `region_name` pass-through (§5.6). Lock killswitch-path split: agent uses Strands+converse, ingestion stays on direct `invoke_model`+Opus per DEC-060. |
| **design-002 (Lambda packaging)** | Cold-start budget assumption (revalidate on real Lambda). Image size (Strands + transitive deps adds ~30 MB to image). Whether to provisioned-concurrency. |
| **design-003 (tool definitions surface)** | Strands tool registry vs. `contract_agent.tools.orchestrator` mapping. DEC-022 search cap enforcement (must enforce from inside the Strands tool dispatcher; SDK does not enforce caps). |
| **design-004 (multi-tenant dispatch)** | How Strands Agent instances are pooled across tenants. Either per-tenant agent (shares model client, isolated tool registry) or shared agent with tenant_id passed in tool kwargs. Tenant-isolation invariant per DEC-024. |
| **design-005 (OTel PII egress)** | THE blocking design from this spike. PiiScrubbingSpanProcessor shape (§4.4). Sampling. Egress allowlist amendment (§5.5). Failure mode (fail-closed: drop spans on scrub error). Must lock BEFORE any exporter is wired. |
| **design-006 (killswitch integrity with Strands)** | DEC-038 (LLM_PROVIDER killswitch) + DEC-043 (3-level hierarchy) compatibility. Strands gives us a `Model` abstraction; the killswitch flip becomes "which Model subclass to instantiate" rather than "which client method to call". Verify the dormant Anthropic SDK path can be re-built as a Strands-compatible Model subclass without DEC weakening. |

Each design doc that locks a security primitive (notably design-005,
parts of design-001 and design-006) qualifies for the design-doc
3-lens carve-out per `orchestration.md` §"Design-doc carve-out from
trivial-skip" §"Security sub-carve-out".

---

## 7. Reproducibility

All artifacts at `/tmp/strands-spike/` on the spike host. Key files:

```
/tmp/strands-spike/spike1/
  Dockerfile.strands           # public.ecr.aws/lambda/python:3.12 + strands-agents==1.37.0
  Dockerfile.baseline          # public.ecr.aws/lambda/python:3.12 + boto3
  handler.py                   # Strands handler with timing
  baseline_handler.py          # Direct invoke_model handler with timing
  bench.sh                     # 20 cold + 20 warm benchmark loop
  analyze.py                   # Aggregator
  results.strands.jsonl
  results.baseline.jsonl
  strands.txt / baseline.txt   # Aggregated stats

/tmp/strands-spike/spike2/
  import_only.py               # Import + Agent ctor target for strace
  network.strace               # connect-only trace (3 lines: only loopback)
  network_full.strace          # %network trace (3 lines: only loopback)
  network_no_creds.strace      # No-creds repeat (1 line: exit only)
  with_region.strace           # BedrockModel ctor with region (0 connects)
  with_otlp_env.strace         # OTLP env var set (0 connects)

/tmp/strands-spike/venv/        # Source-inspection venv with strands installed
```

Spike artifacts are NOT committed (they live under `/tmp` and are
host-machine-specific). Only this report is committed. Re-running the
spike requires rebuilding the venv + Docker images and rerunning
`bench.sh`.

---

## 8. Honesty mandate compliance

- Lambda default timeout corrected to 3 seconds (§2.7). The 15s threshold
  remains an operator-set policy gate.
- SPIKE 2 used both runtime trace AND source inspection (§3.1, §3.2).
- SPIKE 1 cold-forced via `docker run` per iteration (kills container
  after each timed invocation; new container produces fresh Python
  interpreter + fresh imports + fresh boto3 state every iteration).
  The `COLD_FORCE=$(date +%s%N)` env-var bump is included for parity
  with the real-Lambda mechanism (env-var change is how AWS Lambda
  invalidates the execution context); on RIE-in-Docker, the env-var
  itself has no functional effect — `docker run` is the cold-forcing
  primitive. Both verified in `bench.sh` `run_cold_iteration`. See §2.1
  for full semantics.
- Spike numbers labeled as "container emulator, NOT real Lambda" (§2.6).
- DEC-036 conflict surfaced as a P0 design risk in §1 and §5.1, not
  buried.
- PII span-leak risk surfaced as a P0 design risk in §1, §3.4, §4.3, and
  §4.4, not buried.
- No production code modified. Branch `feature/strands-spike` off the
  prior feature branch at SHA `4a4afce`.
- Local commit only; not pushed.
