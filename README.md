# Governium — Contract Management Platform

**Multi-tenant SaaS platform for AI-powered contract advisory in EPC construction projects.**

Architecture White Paper: `GOV/ARCH/WP/2026-001 v1.0`

## What This Does

Governium enables engineering teams to query their project documents, classify contractual events, calculate contractual deadlines, and generate bilingual (EN/BG) notices — all grounded in the client's own ingested documents via RAG (Retrieval-Augmented Generation).

When the local corpus does not answer a question, the agent can escalate to an on-demand external search over public legal databases (UK courts, EU legislation, investment arbitration tribunals, World Bank project documents) and cite the public record by URL. Every such escalation is budget-gated and cached.

**Key principle:** Zero hardcoded contract-standard content. All contractual knowledge comes from the customer's ingested documents or from lawfully-accessed public case law. This is a legal requirement (contract standards are copyrighted) and a productization requirement (the platform must work with any book/edition the customer has licensed).

## Architecture

- **Compute:** AWS Lambda (eu-central-1 only)
- **Vector DB:** ChromaDB on EFS, SQS-serialized writes
- **Auth:** Cognito with JWT-based tenant isolation
- **Models:** Claude Opus (reasoning) + Sonnet (classification/reranking). Fail closed — no Sonnet substitution for Opus tasks.
- **Frontend:** React 18 SPA on CloudFront + S3
- **IaC:** Terraform (separate repo: `governium-infra`)
- **CI/CD:** GitHub Actions

See the white paper for full architecture details and decision rationale.

## Repository Structure

```
governium/
├── contract_agent/              # Application code
│   ├── agent.py              # Main conversation loop
│   ├── handler.py            # Lambda entry point
│   ├── config.py             # Environment config
│   ├── compliance.py         # EU AI Act Art.50 output decorator
│   ├── data/
│   │   ├── contract.py       # ChromaDB RAG search (DataSource interface)
│   │   ├── ingest.py         # Document ingestion pipeline
│   │   ├── reranker.py       # LLM-based result reranking (Sonnet)
│   │   └── source.py         # DataSource abstract interface
│   ├── prompts/
│   │   └── system_prompt.py  # Dynamic system prompt construction
│   ├── state/
│   │   └── local_store.py    # Local dev session storage (→ DynamoDB)
│   └── tools/
│       ├── orchestrator.py   # Event classification
│       ├── notice.py         # Bilingual contractual notice generation
│       └── deadline.py       # Deadline calculation
├── tests/                    # Test suite (pytest)
├── requirements.txt          # Production dependencies
├── requirements-dev.txt      # Dev/test dependencies
├── .github/workflows/
│   └── pr.yml                # PR validation pipeline
├── .pre-commit-config.yaml   # Gitleaks pre-commit hook
└── .gitignore
```

## Local Development Setup

### Prerequisites

- Python 3.12+
- An Anthropic API key (get one at https://console.anthropic.com)

### Setup

```bash
# Clone the repo
git clone git@github.com:YOUR_USERNAME/governium.git
cd governium

# Create and activate virtual environment
python3.12 -m venv .venv
source .venv/bin/activate

# Install dependencies (includes dev tools)
pip install -r requirements-dev.txt

# Download spaCy English model
python -m spacy download en_core_web_sm

# Install pre-commit hooks (Gitleaks secret scanning)
pre-commit install

# Create .env file (NEVER commit this)
echo "ANTHROPIC_API_KEY=your-key-here" > .env
echo "RUNTIME=local" >> .env
```

### Running Tests

```bash
pytest tests/ -v
```

### Development Workflow

1. Create a feature branch from `dev`: `git checkout -b feature/your-feature dev`
2. Make changes, commit (Gitleaks runs on every commit)
3. Push and open a PR to `dev`
4. CI pipeline runs: Gitleaks → SonarCloud → Snyk (Python + Node) → pip-licenses → Tests
5. All checks must pass before merge

### Branch Strategy

| Branch | Purpose | Deploys To |
|--------|---------|------------|
| `dev` | Active development. PRs merge here. | Dev environment |
| `staging` | Promotion from dev. Integration testing. | Staging environment |
| `main` | Production releases. Manual approval required. | Production |

## Security

- **Secrets:** Managed via AWS Secrets Manager in production. Local dev uses `.env` (gitignored).
- **Secret scanning:** Gitleaks pre-commit hook + CI pipeline scan on every PR.
- **SAST:** SonarCloud scans Python and JavaScript code on every PR.
- **Dependencies:** Snyk scans Python (`requirements.txt`) and Node.js (`frontend/package.json`) for known CVEs on every PR.
- **Licenses:** `pip-licenses` generates an SBOM and blocks GPL/AGPL Python dependencies; `license-checker` enforces the same on the frontend.
- **Tenant isolation:** `tenant_id` extracted from validated JWT only — NEVER from request body.

## Related Repositories

- **governium-infra** — Terraform infrastructure code (VPC, Lambda, Cognito, DynamoDB, etc.)

## Compliance

This platform addresses 86 regulatory and technical compliance items spanning EU AI Act, GDPR, NIS2, eIDAS, PLD 2024/2853, Bulgarian national laws, Anthropic AUP, OWASP LLM Top 10, and AWS security best practices. See the white paper for the complete compliance mapping.

## License

**CONFIDENTIAL — Internal Use Only.** This is proprietary software. Unauthorized distribution is prohibited.
