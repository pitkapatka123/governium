# Governium App Repo — CI/CD Workflows

Operational reference for the GitHub Actions pipelines in this directory.
For the infra repo's workflows see
`infrastructure/governium-infra/.github/workflows/README.md`.

Whitepaper refs: §5.4 #73, §11. Binding DECs: DEC-029 (version pins),
DEC-032 (`contract_agent` rename), DEC-033 (`.gitattributes`), DEC-040
(Dockerfile base pin).

---

## Pipeline topology

```
PR → pr.yml
       gitleaks (gate)
         ├→ sonarcloud      (SAST + quality gate)
         ├→ snyk             (Python + Node SCA, --severity-threshold=high)
         ├→ pip-licenses     (SBOM + GPL/AGPL block)
         └→ pytest           (full suite; brand regression wall per DEC-031)

push main → release.yml                  workflow_dispatch → release.yml
  guard                                    guard
    ├→ build-backend-image                   ├→ build-backend-image   (skipped if image_digest supplied)
    │    build → snyk docker → push          │
    │    capture immutable sha256 digest     ├→ build-frontend
    │                                        │    build → snyk node → artifact
    └→ build-frontend                        │
         build → snyk node → artifact        ├→ deploy-frontend          (env-gated)
                                             │    S3 sync → CF invalidation
                                             │
                                             ├→ terraform-apply-trigger  (env-gated)
                                             │    repository_dispatch → governium-infra/apply.yml
                                             │    poll & wait for completion
                                             │
                                             └→ post-deploy-smoke
                                                  /health probe
```

**push-to-main** warms the registry on every merge: backend image is
built and pushed, frontend bundle is built and archived. No deploy. This
guarantees a rollback target exists for every commit that ever reached
main.

**workflow_dispatch** is the only way to deploy. Inputs:

| Input | Type | Required | Purpose |
|---|---|---|---|
| `environment` | choice: `dev` / `staging` / `prod` | yes | Target environment. Drives ECR repo name, CF distribution lookup, GitHub environment gate. |
| `confirm` | string | yes | Must be literal `APPLY` or the guard job fails. Defends against fat-fingered Actions-UI dispatch. |
| `image_digest` | string | no | If set (e.g. `sha256:abc123...`), skips the backend build and deploys this digest. This is the rollback path. |

---

## Why DIGEST, not just an immutable tag

ECR is configured `image_tag_mutability = "IMMUTABLE"` in
`infrastructure/governium-infra/modules/ecr/main.tf`. That flag prevents
a tag from being **overwritten** — once `:sha-abc` points at a set of
bytes, it cannot be repointed.

But the semantics are still "this string refers to that image." A
**digest** (`sha256:...`) is cryptographically bound to the image
manifest bytes. If downstream Terraform consumes `governium-dev-
contract-agent@sha256:abc123...`, the Lambda that gets created is
provably running those exact bytes.

So: every build captures the digest via `aws ecr describe-images
--query 'imageDetails[0].imageDigest'` and surfaces it as a job output.
The `terraform-apply-trigger` job passes that digest into the infra
repo's `apply.yml` as `client_payload.image_digest`. The infra
workflow's Terraform applies it as `-var="image_digest=sha256:..."`.
The `:sha-<commit>` tag is still there for human readability in the
ECR console, but the contract between release and infra is the digest.

---

## AWS authentication — no long-lived secrets

Both workflows (and the sibling infra workflows) use **AWS OIDC** via
`aws-actions/configure-aws-credentials@v5`. No AWS access keys live in
GitHub Actions secrets.

The role ARN is stored as a **non-secret repository variable** so it
appears in the run log (useful for debugging trust-policy mismatches):

| Variable | Purpose |
|---|---|
| `vars.AWS_ROLE_TO_ASSUME` | PR pipeline role (read-mostly — SecretsManager + SonarCloud + Snyk). Used by `pr.yml`. |
| `vars.AWS_ROLE_TO_ASSUME_DEPLOY` | Release pipeline role (higher privilege — ECR push, S3 sync, CloudFront invalidation, SecretsManager read for cross-repo dispatch token). Used by `release.yml`. |

The two roles are deliberately separated so a PR run cannot
accidentally mutate infrastructure.

---

## Scanner + deploy tokens in AWS Secrets Manager

Tokens needed by CI live in Secrets Manager, fetched at run time via
`aws-actions/aws-secretsmanager-get-secrets@v2` with
`parse-json-secrets: true` + `name-transformation: uppercase`.

### `github/governium/scanners` (existing — used by `pr.yml` and `release.yml`)

```json
{
  "SNYK_GHA_TOKEN":  "…",
  "SONAR_GHA_TOKEN": "…"
}
```

After load the action exposes these as environment variables:
- `$GITHUB_GOVERNIUM_SCANNERS_SNYK_GHA_TOKEN`
- `$GITHUB_GOVERNIUM_SCANNERS_SONAR_GHA_TOKEN`

Both workflows then re-export them as `SNYK_TOKEN` / `SONAR_TOKEN` via
`$GITHUB_ENV` so the downstream Snyk / SonarCloud actions find them.

### `github/governium/deploy` (NEW — used by `release.yml` only)

```json
{
  "INFRA_REPO_PAT": "ghp_...",
  "GITHUB_APP_ID":  null
}
```

- `INFRA_REPO_PAT` — fine-grained personal access token scoped to
  `pitkapatka123/governium-infra` with **contents: read**, **actions:
  write** (needed for `repository_dispatch` write), **metadata: read**.
  Expires in 90 days and must be rotated.
- `GITHUB_APP_ID` — reserved. Populated when the PAT is migrated to a
  GitHub App installation token (follow-up task, see below).

Loaded into env as `$GITHUB_GOVERNIUM_DEPLOY_INFRA_REPO_PAT` and used
by the `gh` CLI in the `terraform-apply-trigger` job.

**Follow-up hardening:** replace the PAT with a GitHub App. PATs are
coupled to a human account and carry audit-trail ambiguity. A GitHub
App installation token is short-lived, org-level, and auditable as
"the App did it." Owner of the follow-up: `cicd-engineer`.

---

## Required repository variables (non-secret)

| Variable | Used by | Purpose |
|---|---|---|
| `vars.AWS_ROLE_TO_ASSUME` | `pr.yml` | PR pipeline OIDC role ARN. |
| `vars.AWS_ROLE_TO_ASSUME_DEPLOY` | `release.yml` | Release pipeline OIDC role ARN (higher privilege). |
| `vars.SONAR_ORG_KEY` | `pr.yml` | SonarCloud organization key. |
| `vars.SONAR_PROJECT_KEY` | `pr.yml` | SonarCloud project key. |
| `vars.CF_DIST_ID_DEV` | `release.yml` | CloudFront distribution ID used by `deploy-frontend` in `dev`. Populated after first infra apply. |
| `vars.CF_DIST_ID_STAGING` | `release.yml` | Same, for `staging`. |
| `vars.CF_DIST_ID_PROD` | `release.yml` | Same, for `prod`. |

---

## GitHub environments (manual approval gates)

`release.yml` uses six GitHub environments:

| Environment | Guards | Recommended protection |
|---|---|---|
| `dev-frontend` | `deploy-frontend` job in `dev` | No approval (dev is fast-iteration). |
| `staging-frontend` | `deploy-frontend` job in `staging` | Single reviewer. |
| `prod-frontend` | `deploy-frontend` job in `prod` | Two reviewers. |
| `dev-apply` | `terraform-apply-trigger` job in `dev` | No approval. |
| `staging-apply` | `terraform-apply-trigger` job in `staging` | Single reviewer. |
| `prod-apply` | `terraform-apply-trigger` job in `prod` | **Two reviewers + 5-minute wait timer.** |

Protection is configured in repo Settings → Environments. The
workflow file cannot bypass the gate — GitHub enforces it.

---

## How to trigger a release

```bash
# Fresh deploy to dev
gh workflow run release.yml \
  -f environment=dev \
  -f confirm=APPLY

# Staging
gh workflow run release.yml \
  -f environment=staging \
  -f confirm=APPLY

# Prod (requires environment approvers to click Approve)
gh workflow run release.yml \
  -f environment=prod \
  -f confirm=APPLY

# Rollback dev to a prior digest (skip backend build)
gh workflow run release.yml \
  -f environment=dev \
  -f confirm=APPLY \
  -f image_digest=sha256:OLD_DIGEST_HERE
```

---

## Action pinning (and the `@master` hardening TODO)

Current action refs in this workflow family:

- `actions/checkout@v6`
- `actions/setup-python@v5`
- `actions/setup-node@v4`
- `actions/upload-artifact@v4` / `actions/download-artifact@v4`
- `aws-actions/configure-aws-credentials@v5`
- `aws-actions/aws-secretsmanager-get-secrets@v2`
- `gitleaks/gitleaks-action@v2`
- `SonarSource/sonarqube-scan-action@v7`
- `SonarSource/sonarqube-quality-gate-action@v1.2.0`
- `snyk/actions/python-3.12@master`
- `snyk/actions/node@master`
- `snyk/actions/docker@master`

**`@master` on Snyk is a known weakness.** Snyk does not cut versioned
releases of its action repo. The mitigation is to (a) keep the Snyk
token scope-limited in the org org-level Snyk config, and (b) audit the
Snyk action repo's commit history periodically. Hardening path: fork
the action into `pitkapatka123/snyk-actions-pinned` and ref by SHA.
Tracked as a follow-up in this file; owner `cicd-engineer`.

---

## Things you must NOT change

- Do NOT lower `--severity-threshold` on Snyk below `high` in any stage.
- Do NOT remove the `gitleaks` fail-fast gate from `pr.yml` or
  `release.yml`.
- Do NOT replace Snyk with Trivy or any other scanner in `release.yml`
  — the toolchain convergence with `pr.yml` is intentional. A prior
  draft used Trivy; it was rejected because it forked the mental model.
- Do NOT consume the image by `:sha-*` tag downstream. Always consume
  by DIGEST. If a Terraform variable is named `image_tag`, rename it.
- Do NOT change ECR `image_tag_mutability` to `MUTABLE`. The rollback
  workflow depends on IMMUTABLE.
- Do NOT add `-auto-approve` anywhere without the `confirm=APPLY`
  input AND the GitHub environment gate both being in place.
- Do NOT skip pre-commit hooks with `--no-verify` on commits destined
  for `main`.
- Do NOT force-push to `main`.
- Do NOT unpin the Dockerfile base image (DEC-040). `cicd-engineer`
  rejects any PR that regresses the pin.
- Do NOT introduce GitHub Actions encrypted secrets for API tokens —
  route them through AWS Secrets Manager + OIDC.

If any of these need to change, open an issue and get sign-off from
`cicd-engineer` and the `security-auditor` lens before merging.
