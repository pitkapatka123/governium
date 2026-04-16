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

### I07 — `dev-latest` is forbidden

**Rule:** no workflow, script, or operator command in this repo pushes
a `dev-latest` (or `*-latest`) tag to ECR. Every push is tagged
`sha-<full-commit>` and, optionally, `branch-<safe-branch>`. ECR
`image_tag_mutability = "IMMUTABLE"` means a second push to an
existing tag fails hard, so `dev-latest` would break the second
deploy. The unique-per-push tag + digest-capture pattern avoids that
class of failure entirely without weakening IMMUTABLE.

**For Cycle 3 (feature branch deploy):** since `release.yml` only
triggers `push:` on `main`, deploys from `feature/*` must use
`workflow_dispatch` (see "How to trigger a release" below). The
manual-dispatch path runs the same `build-backend-image` job and
captures the same digest — no parallel tagging scheme exists.

**Local developer builds (WSL / workstation):** the only sanctioned
local path is `infrastructure/governium-infra/environments/dev/intermission.sh`,
which tags `sha-<full-commit>` (single push, ECR IMMUTABLE-safe). **If
you are running a one-off `docker build && docker push` manually, tag
it `sha-$(git rev-parse HEAD)` — never `dev-latest`, `latest`,
`bootstrap`, or any other mutable-looking tag (ECR rejects a second
push under the same tag).** After push, capture the digest via
`aws ecr describe-images` and feed it to Terraform as
`image_digest=sha256:...`, not as a tag.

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

## spaCy models publish — `spacy-models.yml`

Separate workflow. Downloads the 22 language model wheels +
`xx_ent_wiki_sm` fallback (23 wheels total; list authoritative in
`infrastructure/governium-infra/modules/spacy_uploader/scripts/spacy_models.sha256`
— the sha256 manifest IS the model list), verifies each wheel against
the DEC-063 sha256 manifest, installs them, tars the extracted model
dirs, and uploads to S3.

**Why out-of-VPC:** DEC-063 puts spaCy models on EFS (decoupled from the
Docker image). The prior design had a VPC-bound Fargate task download
from `objects.githubusercontent.com` at runtime; DEC-044's Route53 DNS
Firewall (VPC-wide) blocks that egress and the allowlist intentionally
does not cover pypi/github. Moving the download to GitHub Actions keeps
the VPC egress story clean.

**Trigger:** `workflow_dispatch` only (a commented-out `push` trigger
for future `requirements-spacy.txt` is scaffolded but disabled).
Inputs: `environment` (dev/staging/prod), `spacy_version` (default
`3.7.1`, must match the manifest), `force_rebuild` (default false).

**Outputs:** two S3 objects per run:
- `s3://governium-<env>-spacy-models-<account>/versions/sha-<commit>.tar.gz` (immutable per-commit)
- `s3://governium-<env>-spacy-models-<account>/latest.tar.gz` (mutable pointer; Fargate reads this)

**Auth:** OIDC assume
`arn:aws:iam::<account>:role/governium-<env>-spacy-models-ci`.

**Idempotency:** re-running for the same commit with `force_rebuild=false`
only refreshes `latest.tar.gz` — no re-download, no re-upload of the
versioned object.

### DEC-063 wheel-hash tamper defense — verified at GHA time

The sha256 wheel-hash manifest at
`infrastructure/governium-infra/modules/spacy_uploader/scripts/spacy_models.sha256`
is the **PRIMARY tamper defense** for the spaCy supply chain (DEC-063).
In the S3-mediated topology the check MUST run in this GitHub Actions
workflow — it is the trust boundary where `pypi/github → our-infra`
handover happens. Fargate only extracts the pre-verified tarball; it
no longer touches upstream wheel URLs.

Flow:
1. **Cross-repo sparse checkout** of the manifest from
   `pitkapatka123/governium-infra` (see auth decision record below).
   Only the one file is pulled; no infra source code lands on the runner.
2. **`curl` each wheel** from `github.com/explosion/spacy-models/releases`
   into `/tmp/spacy-wheels/`. Filenames are derived from the manifest
   itself — the manifest IS the model list, no duplicated hardcoded
   list in the workflow.
3. **`sha256sum --check --strict --status`** verifies ALL wheels against
   the manifest in one shot. Exit non-zero on any mismatch (hard-fail;
   no "warn and continue" mode).
4. **`pip install --no-index --no-deps --find-links /tmp/spacy-wheels`** —
   pins pip to the verified directory, blocks surprise transitive
   downloads. spaCy itself was installed pinned in the previous step,
   so `--no-deps` is safe for the model packages.
5. For each installed model, `cp -a $(python -c "import <model>; print(<model>.__path__[0])") /tmp/spacy-models-out/<model>/`.
6. `rm -rf /tmp/spacy-wheels` — only the extracted model dirs ship in
   the tarball; `.whl` files never leave the runner.

Fargate's role is now strictly **extraction of a pre-verified tarball**:
it `tar -xzf latest.tar.gz -C /mnt/efs/models/spacy`, no hashing, no
re-downloading. The DEC-063 manifest check has moved fully to GHA where
hashes and SHA-pinned actions apply.

### Cross-repo manifest auth

The manifest lives in `pitkapatka123/governium-infra`. This workflow
runs under `pitkapatka123/governium-claude-lab`. Both repos share the
same owner, so **the default `GITHUB_TOKEN`** issued to this workflow
is the first-choice auth path. It works provided either (a) the infra
repo is public, or (b) the infra repo has its Actions → General →
"Access" setting configured to allow this app repo to check it out.

**Fallback path if `GITHUB_TOKEN` fails at runtime** (403/404 on
checkout): the fine-grained PAT `INFRA_REPO_PAT` already exists in the
`github/governium/deploy` AWS Secrets Manager secret (scoped
`contents: read` on governium-infra, used by `release.yml` for
`repository_dispatch`). Load it via
`aws-actions/aws-secretsmanager-get-secrets@v2` before the checkout
step and rewire `token:` to reference
`$GITHUB_GOVERNIUM_DEPLOY_INFRA_REPO_PAT`.

OIDC-auth'd secret manifest fetch (option 3) was considered and
rejected for this workflow — the manifest is not a secret (only its
trust provenance matters) and OIDC→SecretsManager→manifest-string
would add a redundant hop when the GitHub-native cross-repo checkout
already provides the audit trail we need.

**Plugs into Fargate uploader** (infra repo, `modules/spacy_uploader/`):
the task reads `latest.tar.gz` over the S3 Gateway VPC endpoint and
extracts into EFS at `/mnt/efs/models/spacy/<name>/`, matching
`contract_agent/data/pii.py::_EFS_MODEL_ROOT`. Wheel hash verification
has moved upstream to GHA (see above) — Fargate no longer runs
`sha256sum --check` itself.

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
- `snyk/actions/python-3.12@9adf32b...` (v1.0.0, SHA-pinned)
- `snyk/actions/node@9adf32b...` (v1.0.0, SHA-pinned)
- `snyk/actions/docker@9adf32b...` (v1.0.0, SHA-pinned)

Snyk actions are pinned to SHA digest `9adf32b1121593767fc3c057af55b55db032dc04`
(tag `v1.0.0`). To update: check `git ls-remote --tags https://github.com/snyk/actions.git`
for new releases, verify the SHA, and update all references in `pr.yml` and `release.yml`.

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
- Do NOT push `dev-latest`, `latest`, or any other mutable-looking
  tag to ECR (see "I07 — `dev-latest` is forbidden" above). ECR is
  IMMUTABLE, so a second push under such a tag fails. Every push
  must be `sha-<commit>` (and optionally `branch-<safe>`).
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
