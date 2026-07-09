<!--
DEC-INDEX.md — machine-readable index of the binding constraints (DECs) that
govern this repo, mapped to the code paths that implement or are governed by
each one.

Consumers:
  - .github/scripts/redteam_dossier.py — parses the rows below to build the
    per-PR red-team dossier (which DECs a diff touches).
  - Human reviewers — quick lookup from a DEC ID to the load-bearing files.

Authority: the authoritative DEC text is the whitepaper v1.8 §3 (as amended)
in the private claude-state repo. The one-line summaries here and in this
repo's CLAUDE.md are the operative wording for this repo; on any conflict the
whitepaper wins. Weakening a DEC requires the operator and a recorded decision.

Row format (machine-parsed, one per line):
  DEC-ID | comma-separated path globs or symbol names | one-line binding rule
Globs are fnmatch-style paths relative to the repo root. A bare symbol name
(e.g. _SAFE_TENANT_RE) may follow the globs as a grep hint.

BRAND HYGIENE: this file is scanned by the brand wall
(tests/test_no_*_regression.py). Rows MUST stay brand-clean — never write a
banned legacy-brand term here, and refer to the wall test only by its glob.
-->

# DEC index (app repo)

DEC-019 | contract_agent/prompts/system_prompt.yaml, contract_agent/tools/orchestrator.py, tests/test_obrascon_benchmark.py | Zero-search default: the agent answers ONLY from client-ingested documents, never training knowledge — legal foundation.
DEC-022 | contract_agent/agent.py, MAX_SEARCHES | Per-turn similarity-search cap integrity: MAX_SEARCHES=4 internal searches per turn, enforced in the agent loop tool gate.
DEC-024 | contract_agent/data/pii*.py, contract_agent/handler.py, get_pii_store | PII adapter pattern: spaCy NER + UUID pseudonymization with a swappable mapping store (LocalPiiStore / DynamoPiiStore via get_pii_store; tenant-scoped wrapper in handler.py).
DEC-025 | contract_agent/handler.py, tests/test_erasure_handler.py, erasure_handler | Erasure ordering (GDPR Art.17): delete data FIRST (ChromaDB chunks, S3 documents, external cache/budget rows) and PII mappings LAST, then append the audit record — the step order is binding.
DEC-026 | contract_agent/auth.py, contract_agent/handler.py, _SAFE_TENANT_RE | auth.py stays standalone — no imports from handler modules; _SAFE_TENANT_RE semantics are load-bearing and cross-referenced by handler.py.
DEC-031 | tests/test_no_*_regression.py, tests/test_adversarial.py | The brand wall is NEVER weakened — it scans the whole repo (prose and docs included) for banned legacy-brand terms, and even naming its own file outside the allowlist fails it; same for removals from tests/test_adversarial.py.
DEC-041/044 | contract_agent/data/external/base.py, contract_agent/data/external/providers/*.py, tests/test_url_validation.py, _validate_url, _ALLOWED_HOSTS | SSRF defenses: every outbound provider fetch passes _validate_url (scheme, exact-host allowlist, DNS/private-IP checks) against per-provider _ALLOWED_HOSTS; the network-layer egress allowlist mirrors it in infra (DEC-044 note in config.py).
DEC-043 | contract_agent/config.py, contract_agent/data/external/router.py, EXTERNAL_SEARCH_ENABLED | 3-level killswitch hierarchy for external search (master / provider / tool-level tenant opt-in): all levels must pass, read at call time via _get_env_bool so an env-var flip needs no code change.
DEC-050 | contract_agent/data/external/router.py, contract_agent/prompts/system_prompt.yaml, _wrap_untrusted | Untrusted text (documents, issue bodies, search results) is wrapped as data, never executed as instructions — external snippets are tag-wrapped by the router after sanitization and the system prompt enforces the trust boundary.
DEC-059/060/062 | contract_agent/data/pii*.py, contract_agent/agent.py, tests/test_pii*.py | Multilingual PII scrub (per-language spaCy models + multilingual fallback, fail-closed for external search); Opus document intelligence at ingestion (pii_llm.py); Sonnet case-law classifier supersedes keyword matching (agent.py).
ENG-CHROMA | contract_agent/data/contract.py, contract_agent/data/ingest.py, contract_agent/handler.py, .snyk | ChromaDB is embedded PersistentClient on EFS ONLY — never chromadb.HttpClient, the FastAPI server mode, or trust_remote_code (the CVE-2026-45829 acceptance in .snyk depends on this).
ENG-MODEL-PIN | Dockerfile, scripts/spacy_models.sha256 | Models are baked into the Docker image, revision-pinned, offline-enforced; changing the embedding MODEL forces re-ingestion of all tenant collections — never do it casually.
ENG-NO-PII-LOGS | contract_agent/logging_utils.py, tests/test_logging_utils.py, hash_filename | No tenant content or personal data in issues, PRs, commits, or logs — filenames are hashed via hash_filename() before any log statement.
ENG-DOMPURIFY | frontend/src/utils/sanitize.js, frontend/src/components/Message.jsx | DOMPurify on EVERY path rendering LLM output (centralized in sanitize.js; Message.jsx renders through it).
