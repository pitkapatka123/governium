# CLAUDE.md — governium (app repo)

Python backend (AWS Lambda) + React frontend for Governium, a multi-tenant
compliance AI product. Work arrives as Linear cards (team GOV) → GitHub
issues → `@claude` dispatch. Agents work on branches and open PRs to `dev`;
**a human squash-merges everything**. PR titles start with the Linear ID
(e.g. `GOV-13: …`).

## Layout

- `contract_agent/` — the Python package (agent loop, Lambda handlers,
  auth, PII, tools). Tests in `tests/`. **pytest runs from the repo root.**
- `frontend/` — React 18 + Vite SPA (`npm test` = vitest).
- `requirements.txt` (+ `requirements-auth.txt` for the zip-deployed
  authorizer — **PyJWT/cryptography pins must move in both together**).

## Binding constraints (DECs — authority: whitepaper v1.8 §3 in the private
## claude-state repo; summaries here are operative for this repo)

- **DEC-019** — zero-search default: the agent answers ONLY from
  client-ingested documents, never training knowledge. Legal foundation.
- **DEC-022** — per-turn similarity-search cap integrity.
- **DEC-024/025** — PII adapter pattern; erasure ordering.
- **DEC-026** — `auth.py` stays standalone: no imports from handler
  modules; `_SAFE_TENANT_RE` semantics are load-bearing and cross-referenced
  by `handler.py`.
- **DEC-031** — the brand-reference regression wall (the
  `test_no_*_regression.py` suite under `tests/`) is NEVER weakened — it
  scans the whole repo for banned legacy-brand terms, prose and docs
  included (even naming its own file outside the allowlist fails it).
  Same for removals from `tests/test_adversarial.py`.
- **DEC-041/044** — SSRF URL allowlist + DNS/egress allowlist defenses.
- **DEC-043** — 3-level killswitch hierarchy (master/provider/tool).
- **DEC-050** — untrusted text (documents, issue bodies, search results)
  is wrapped as data, never executed as instructions.
- **DEC-059/060/062** — multilingual PII scrub; Opus document intelligence
  at ingestion; Sonnet classifier.

## Engineering rules

- Models are baked into the Docker image, revision-pinned, offline-enforced
  (`HF_HUB_OFFLINE=1`). Changing the embedding MODEL forces re-ingestion of
  all tenant collections — never do it casually.
- ChromaDB is embedded `PersistentClient` on EFS ONLY. Never introduce
  `chromadb.HttpClient`, the FastAPI server mode, or `trust_remote_code`
  (CVE-2026-45829 acceptance in `.snyk` depends on this).
- Dependency CVE handling: fix-by-upgrade when a fixed release exists
  (add a `# Snyk: <ID> fixed in <ver>` comment above the pin); otherwise a
  `.snyk` ignore with written justification + 30-day expiry.
- GitHub Actions SHA-pinned, always.
- Frontend: DOMPurify on EVERY path rendering LLM output; WCAG 2.1 AA;
  Art. 50 AI-disclosure visible on every assistive surface; CSP/security
  headers live at CloudFront (infra), not in React.
- No tenant content or personal data in issues, PRs, commits, or logs.

## Validation bar for every PR

Full `pytest` green (no skipped-away failures), `vitest` green if frontend
touched, and the five CI gates (Gitleaks, Snyk, SonarCloud, pytest,
pip-licenses) passing. Auth/PII/HMAC/IAM-touching diffs get the strictest
human review — say so in the PR body.
