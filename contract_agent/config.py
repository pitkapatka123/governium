# ============================================================
# Governium — Application Configuration
# Ref: GOV/ARCH/WP/2026-001 v1.0
#
# Two runtime modes:
#   RUNTIME="local"  — local development with .env files (default)
#   RUNTIME="lambda" — production AWS Lambda, all config from
#                      environment variables and Secrets Manager
#
# KEY DECISIONS:
#   DEC-001: API key lives in Secrets Manager, not env vars.
#            Env vars are visible in Lambda console, CloudWatch,
#            and process listings. Secrets Manager provides
#            encryption, rotation, and audit trail.
#
#   ADR #9:  Fail closed. If Secrets Manager is unreachable,
#            the Lambda MUST fail — never fall back to an env var
#            or hardcoded key. A degraded Lambda that silently
#            uses a stale key is worse than a failed Lambda.
#
#   Compliance #76: Model strings are constants, not configurable.
#            Changing the model changes output quality, compliance
#            behavior, and cost. It must go through a code change,
#            PR review, and test pass — never a silent env var swap.
# ============================================================

import os
import json
import logging
from datetime import datetime
from typing import Literal

logger = logging.getLogger(__name__)

# ---- Runtime mode ----
# Read BEFORE dotenv so Lambda mode never touches the filesystem.
RUNTIME = os.environ.get("RUNTIME", "local")

# ---- Local mode: load .env for development ----
# In lambda mode, all config comes from Lambda environment variables
# (set by Terraform) and Secrets Manager. No filesystem config.
if RUNTIME == "local":
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

# ---- Environment (dev / staging / prod) ----
ENVIRONMENT = os.environ.get("ENVIRONMENT", "dev")

# ---- LLM provider (ADR #15 — Bedrock killswitch) ----
# Default provider is AWS Bedrock (eu-central-1, EU inference profiles).
# Env var override LLM_PROVIDER=anthropic flips to the dormant direct-
# Anthropic SDK path, kept on as a killswitch for Bedrock incidents.
#
# This is the ONLY config constant that may be overridden by env var
# in the LLM routing path. Model IDs stay pinned (compliance #76, DEC-021).
# The override exists so an admin can flip the switch without a redeploy
# during a Bedrock incident — matching the future killswitch UI.
#
# Both providers consume the exact same request body shape (Anthropic
# Messages API format). Bedrock's invoke_model accepts this format with
# one extra field (anthropic_version). See contract_agent/llm_client.py.
LLM_PROVIDER: Literal["bedrock", "anthropic"] = os.environ.get(
    "LLM_PROVIDER", "bedrock"
)  # type: ignore[assignment]

# ---- Model constants (compliance #76, DEC-021, ADR #15) ----
# These are NOT read from env vars. A model change alters output quality,
# compliance posture, and cost. It requires a code change + PR + test.
# ADR #4: Opus for reasoning, Sonnet for classification/reranking.
#
# ADR #15 model format:
#   The primary constants use AWS Bedrock EU cross-region inference
#   profile identifiers. These profiles route to 6 EU destination regions
#   only (eu-central-1, eu-north-1, eu-south-1, eu-south-2, eu-west-1,
#   eu-west-3). Zero US routing. Schrems II compliant.
#
#   The "_ANTHROPIC" constants are the direct-Anthropic-API equivalents,
#   used only when LLM_PROVIDER="anthropic" (killswitch). They are kept
#   current so the dormant fallback is ready without a code change.
#
# NOTE for infra-engineer: the Lambda IAM policy for the Query Lambda
# must grant `bedrock:InvokeModel` on BOTH ARN forms for EACH model:
#   1. The inference profile ARN, in the Lambda's region:
#      arn:aws:bedrock:eu-central-1:{account_id}:inference-profile/
#        eu.anthropic.claude-opus-4-6-v1
#   2. The underlying foundation model ARNs in all 6 EU destination
#      regions (wildcard form works):
#      arn:aws:bedrock:eu-*::foundation-model/anthropic.claude-opus-4-6-v1
# Skipping the foundation-model ARNs causes invocation-time permission
# failures. AWS requires both. Same pair for Sonnet.
MAIN_MODEL = "eu.anthropic.claude-opus-4-6-v1"
CLASSIFIER_MODEL = "eu.anthropic.claude-sonnet-4-6"

# Dormant killswitch fallback — direct Anthropic API model IDs.
# Used only when LLM_PROVIDER="anthropic". Kept current so the fallback
# path is ready immediately if a Bedrock incident requires a flip.
MAIN_MODEL_ANTHROPIC = "claude-opus-4-6"
CLASSIFIER_MODEL_ANTHROPIC = "claude-sonnet-4-6"

# ---- Bedrock Guardrails (Sprint 2 W1 — design-005 sub-decision B) ----
# Phase 1 DENY-only policy applied by AWS Bedrock Guardrails on every
# converse_stream invocation. The Lambda env vars carry the bare guardrail
# ID (NOT the full ARN) and the version string.
#
# Empty default → fail-OPEN on guardrail wiring (design-005 sub-decision C).
# Rationale: a Lambda that refuses to start because the env var is missing
# would block the user-facing query path entirely; that is worse than
# running without guardrails for the duration of an incident. Guardrails
# are defense-in-depth, NOT primary defense — DEC-019 + DEC-031 + DEC-050
# carry the primary load.
#
# Audit-record stamping: an absent / empty value here renders as
# guardrail_status: "not_wired" (design-005 sub-decision D 3-state schema).
# This preserves the regulator-facing distinction between "guardrails ran
# and approved the content" vs "guardrails were not wired at all."
#
# Killswitch interaction (DEC-038): under LLM_PROVIDER=anthropic, the
# AnthropicModel has no equivalent affordance — guardrails do not apply
# regardless of these env vars. Audit record stamps "not_wired" under
# anthropic mode (design-005 sub-decision F).
BEDROCK_GUARDRAIL_ID = os.environ.get("BEDROCK_GUARDRAIL_ID", "")
BEDROCK_GUARDRAIL_VERSION = os.environ.get("BEDROCK_GUARDRAIL_VERSION", "")

# ---- Audit HMAC key version (compliance #8, #83) ----
# The active version of the audit-trail HMAC key. Bumping this constant
# AND writing a new versioned secret to Secrets Manager
# (governium-{env}/audit-hmac-key/{version}) is the rotation procedure.
# Old versions stay in Secrets Manager so historical audit records remain
# verifiable. The version is recorded in every audit record so verifiers
# know which key to use.
AUDIT_HMAC_KEY_VERSION = "v1"

# ---- Phase C — External case-law search escalation (DEC-041..DEC-053) ----
# The external search subsystem is gated by a 3-level killswitch hierarchy
# (DEC-043): master → per-provider → tenant opt-in. All three must be true
# for an external search to fire. Defaults below mirror the DEC-043
# decision: external search is enabled at the master level for dev/test,
# all 4 v1 providers are on, World Bank is DORMANT per D-C2 (Schrems II
# cross-border transfer deferral until Legal sign-off).
#
# Env-var strings kept raw ("true"/"false") so the router can call
# _get_env_bool() at call time and pick up a runtime Lambda env var
# override without a config reload. This matches the LLM_PROVIDER
# killswitch pattern (DEC-038).
EXTERNAL_SEARCH_ENABLED = os.environ.get("EXTERNAL_SEARCH_ENABLED", "true")
EXTERNAL_PROVIDER_UK_CASELAW_ENABLED = os.environ.get(
    "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED", "true"
)
EXTERNAL_PROVIDER_EURLEX_ENABLED = os.environ.get(
    "EXTERNAL_PROVIDER_EURLEX_ENABLED", "true"
)
EXTERNAL_PROVIDER_UK_LEGISLATION_ENABLED = os.environ.get(
    "EXTERNAL_PROVIDER_UK_LEGISLATION_ENABLED", "true"
)
EXTERNAL_PROVIDER_UNCTAD_ENABLED = os.environ.get(
    "EXTERNAL_PROVIDER_UNCTAD_ENABLED", "true"
)
# World Bank is DORMANT per D-C2. Default "false". Flip to "true" via
# env var only AFTER Legal signs off on the cross-border transfer
# assessment. The provider module is present and tested so a single
# env var flip is all that is needed to activate.
EXTERNAL_PROVIDER_WORLDBANK_ENABLED = os.environ.get(
    "EXTERNAL_PROVIDER_WORLDBANK_ENABLED", "false"
)

# Per-session and per-tenant budgets (DEC-051). The per-session cap is
# independent of MAX_SEARCHES in agent.py — 4 internal + 3 external is
# the designed worst case per user turn. The tenant monthly budget is
# the billing circuit breaker for misconfigured integrations.
MAX_EXTERNAL_SEARCHES = 3
EXTERNAL_PROVIDER_MONTHLY_BUDGET = 200

# Cache TTL and wall-clock budget (D-C-perf-A, D-C-perf-B).
# 14 days was chosen over 7 (security hyper-cautious) and 30 (original
# spec, poison window too long). 30 seconds is the total wall clock for
# translation + fan-out + parsing per user question; 8 seconds is the
# per-provider timeout enforced by ExternalSearchProvider._HTTP_TIMEOUT.
EXTERNAL_CACHE_TTL_DAYS = 14
EXTERNAL_SEARCH_TOTAL_BUDGET_SECONDS = 30

# External-cache HMAC key version (DEC-042, DEC-035 pattern). Separate
# secret from the audit HMAC key to reduce blast radius: a leak of one
# key does not compromise the other. Rotation procedure mirrors
# AUDIT_HMAC_KEY_VERSION.
EXTERNAL_CACHE_HMAC_KEY_VERSION = "v1"

# NOTE for infra-engineer (DEC-044): cross-workstream network-layer
# egress allowlist. The Lambda's NAT Gateway route, Security Group
# egress rules, and (optional) AWS Network Firewall allowlist MUST
# permit outbound HTTPS to EXACTLY these hostnames, and no others:
#
#   - caselaw.nationalarchives.gov.uk  (UK Caselaw, ACTIVE)
#   - publications.europa.eu           (EUR-Lex, ACTIVE)
#   - www.legislation.gov.uk           (UK Legislation, ACTIVE)
#   - investmentpolicy.unctad.org      (UNCTAD, ACTIVE)
#   - search.worldbank.org             (World Bank, DORMANT — DO NOT add
#                                       to the NAT allowlist until the
#                                       EXTERNAL_PROVIDER_WORLDBANK_ENABLED
#                                       killswitch is also flipped)
#
# This is defense-in-depth ON TOP of the per-provider _ALLOWED_HOSTS
# allowlist enforced in Python at call time (DEC-041). If the Python
# layer breaks, the network layer still stops exfiltration. If the
# network layer breaks, the Python layer still stops it. Both layers
# exist so either can catch a compromise of the other.

# ---- AWS region ----
# All Governium infrastructure is in eu-central-1. Hardcoded because
# it will never change — data residency is a compliance requirement.
AWS_REGION = "eu-central-1"

# ---- Resource names ----
# Pattern: governium-{env}-{resource}
# Account ID suffix (538661800137) only on globally-unique names (S3 bucket).
# In lambda mode, Terraform sets these as Lambda env vars.
# In local mode, defaults point to the dev environment.
DYNAMODB_TABLE = os.environ.get("DYNAMODB_TABLE", f"governium-{ENVIRONMENT}-tenant-data")
S3_BUCKET = os.environ.get("S3_BUCKET", f"governium-{ENVIRONMENT}-documents-538661800137")
# S3 bucket owner account ID for ExpectedBucketOwner verification (Sonar S7608).
S3_BUCKET_OWNER = os.environ.get("S3_BUCKET_OWNER", "538661800137")
SQS_QUEUE_URL = os.environ.get("SQS_QUEUE_URL")  # Lambda env var only — local mode doesn't use SQS
COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID")  # Lambda env var only
COGNITO_CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID")  # Lambda env var only

# ---- PII mapping table ----
# Separate DynamoDB table for PII UUID→original mappings (compliance #19).
# Isolated from main tenant-data table for least-privilege access.
PII_TABLE = os.environ.get("PII_TABLE", f"governium-{ENVIRONMENT}-pii-mappings")

# ---- Upload-lock table (Sprint 2 W5, docs/upload-lock-design.md § 5.2) ----
# Shared DynamoDB table backing the per-tenant upload-lock primitive
# implemented in contract_agent/upload_lock.py. Single-attribute
# partition key `tenant_id` (NOT the PK/SK composite used by
# tenant-data and pii-mappings) so the IAM `dynamodb:LeadingKeys`
# condition can scope row-level access per-tenant against literal
# `tenant_id` partition-key values. Provisioned at infra commit
# `1b187b7` (environments/dev/shared/dynamodb.tf); Lambda env var set
# at modules/tenant-stack/lambda.tf.
#
# Cross-repo contract: the boto3 call shape in upload_lock.py
# (Key={"tenant_id": tenant_id}) is what `dynamodb:LeadingKeys`
# matches against. Changing this default name does NOT change the
# contract — but a drift between this name and the Terraform-emitted
# Lambda env var WOULD cause a production-only AccessDeniedException
# at first lock-check. The DYNAMODB_TENANT_LOCKS_TABLE env var name is
# the agreed bridge (see infra modules/tenant-stack/lambda.tf).
DYNAMODB_TENANT_LOCKS_TABLE = os.environ.get(
    "DYNAMODB_TENANT_LOCKS_TABLE",
    f"governium-{ENVIRONMENT}-tenant-locks",
)

# ---- Default tenant ID for local development ----
DEFAULT_TENANT_ID = "default"

# ---- EFS / vector store path ----
# In Lambda: EFS access point mounted at /mnt/efs (root access point, fs-06a406f43ed80e87b).
# ChromaDB data lives under /mnt/efs/chromadb/; spaCy models live under
# /mnt/efs/models/spacy/ (DEC-063 pending — Option X single-access-point
# topology). Prior topology mounted a chromadb-scoped access point at
# /mnt/chromadb; migration is safe because dev has zero customer data.
# Locally: ./vector_store directory in the project root.
# WHY different: EFS is not available on dev machines. The local vector_store
# directory mimics the same ChromaDB layout for development parity.
#
# Env-var naming (Cycle 1 F03): infrastructure/governium-infra/modules/lambda
# sets CHROMADB_PATH (plus SPACY_MODELS_PATH for pii.py). Backend reads the
# exact same names so the infra contract is one-to-one. The Python symbol is
# CHROMADB_PATH (no more EFS_MOUNT_PATH) so callers self-document what they
# are pointing at.
CHROMADB_PATH = os.environ.get(
    "CHROMADB_PATH",
    "/mnt/efs/chromadb" if RUNTIME == "lambda" else "./vector_store"
)

# ---- Logging ----
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")

# ---- S3 client config (Sonar S7618: explicit timeouts for Lambda) ----
from botocore.config import Config as BotoConfig
S3_CLIENT_CONFIG = BotoConfig(connect_timeout=5, read_timeout=30, retries={"max_attempts": 2})


# ============================================================
# API Key — Secrets Manager integration
# ============================================================
# Used for the DORMANT Anthropic fallback path only
# (LLM_PROVIDER="anthropic"). The primary Bedrock path uses IAM auth
# and never needs an API key. This function and its secret are kept
# operational so the killswitch can flip without a code change if
# Bedrock has an incident. See ADR #15.
#
# Cold-start caching strategy:
# Lambda containers are reused across invocations ("warm starts").
# We fetch the API key from Secrets Manager ONCE on the first
# invocation (cold start) and cache it at module level. All
# subsequent warm invocations reuse the cached value without
# hitting Secrets Manager again. This avoids adding ~100ms of
# latency to every request.
#
# The cache lives for the lifetime of the Lambda container
# (typically 5-15 minutes of inactivity before AWS recycles it).
# This is acceptable because API keys don't rotate frequently.
# ============================================================

_cached_api_key = None


def get_api_key():
    """
    Return the Anthropic API key.

    Local mode:  reads ANTHROPIC_API_KEY from environment (loaded via dotenv).
    Lambda mode: fetches from Secrets Manager on first call, caches thereafter.

    Raises RuntimeError in lambda mode if Secrets Manager is unreachable (ADR #9).
    """
    global _cached_api_key
    if _cached_api_key is not None:
        return _cached_api_key

    if RUNTIME == "lambda":
        _cached_api_key = _fetch_secret_from_sm()
    else:
        key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY not set in environment. "
                "Create a .env file with your API key or set the env var."
            )
        _cached_api_key = key

    return _cached_api_key


def _fetch_secret_from_sm():
    """
    Fetch API key from AWS Secrets Manager.

    Secret: governium-{env}/anthropic-api-key
    JSON body: {"api_key": "sk-ant-..."}

    ADR #9: Fail closed. If this fails for ANY reason (network, permissions,
    missing secret, malformed JSON), raise RuntimeError. The Lambda must not
    start serving requests without a valid API key.
    """
    import boto3

    secret_name = f"governium-{ENVIRONMENT}/anthropic-api-key"
    try:
        client = boto3.client("secretsmanager", region_name=AWS_REGION)
        response = client.get_secret_value(SecretId=secret_name)
        secret = json.loads(response["SecretString"])
        return secret["api_key"]
    except Exception as e:
        logger.error("Failed to fetch secret '%s' from Secrets Manager: %s", secret_name, e)
        raise RuntimeError(
            f"Failed to fetch API key from Secrets Manager (secret: {secret_name}). "
            f"Lambda cannot start without a valid API key. Error: {e}"
        ) from e


# ============================================================
# Audit HMAC key — Secrets Manager integration (compliance #8, #83)
# ============================================================
# Parallel to get_api_key() above. The audit trail uses a keyed HMAC
# (not plain SHA-256) so that tampering with stored audit records is
# cryptographically detectable: only the legitimate Lambda holding the
# server-side secret can produce a valid HMAC for a given content.
#
# Key storage:
#   Lambda mode: AWS Secrets Manager.
#     Secret name: governium-{env}/audit-hmac-key/{version}
#     Secret value: base64-encoded 32-byte key (Secrets Manager stores
#                   strings, so binary keys must be encoded).
#   Local mode:  AUDIT_HMAC_KEY env var (base64-encoded bytes).
#
# Versioning:
#   AUDIT_HMAC_KEY_VERSION (above) is the active version. Each audit
#   record carries hmac_key_version, so a verifier can fetch the correct
#   historical key after rotation. get_audit_hmac_key_for_version() is
#   the verifier-side entry point.
#
# Fail-closed (DEC-020):
#   No fallback. No auto-generated random key. A missing key raises
#   RuntimeError so misconfiguration cannot silently produce records
#   that no future verifier can validate.
# ============================================================

_cached_audit_hmac_key = None


def get_audit_hmac_key() -> bytes:
    """
    Return the active audit-trail HMAC key as raw bytes.

    Local mode:  reads AUDIT_HMAC_KEY (base64) from environment.
    Lambda mode: fetches from Secrets Manager on first call, caches thereafter.

    Raises RuntimeError in lambda mode if Secrets Manager is unreachable (DEC-020).
    Raises RuntimeError in local mode if AUDIT_HMAC_KEY is unset — never
    auto-generates a key (a silent random key would produce records that
    no future verifier could check).
    """
    global _cached_audit_hmac_key
    if _cached_audit_hmac_key is not None:
        return _cached_audit_hmac_key

    if RUNTIME == "lambda":
        _cached_audit_hmac_key = _fetch_audit_hmac_key_from_sm(AUDIT_HMAC_KEY_VERSION)
    else:
        _cached_audit_hmac_key = _load_audit_hmac_key_from_env()

    return _cached_audit_hmac_key


def get_audit_hmac_key_for_version(version: str) -> bytes:
    """
    Return a specific historical version of the audit HMAC key.

    Used by the verifier path: an audit record carries hmac_key_version,
    and the verifier must fetch THAT version (not the active one) to
    re-derive the HMAC of the original content.

    Does NOT use the active-key cache — each version has distinct bytes.
    Local mode reads AUDIT_HMAC_KEY for the active version only; verifying
    older versions locally is not supported.

    Raises RuntimeError on any failure (fail closed, DEC-020).
    """
    if RUNTIME == "lambda":
        return _fetch_audit_hmac_key_from_sm(version)

    # Local mode: only the active version is available via env var.
    if version != AUDIT_HMAC_KEY_VERSION:
        raise RuntimeError(
            f"Local mode cannot verify audit records signed with key "
            f"version '{version}' — only the active version "
            f"'{AUDIT_HMAC_KEY_VERSION}' is available via AUDIT_HMAC_KEY env var. "
            f"Run verification in lambda mode against Secrets Manager."
        )
    return _load_audit_hmac_key_from_env()


def _fetch_audit_hmac_key_from_sm(version: str) -> bytes:
    """
    Fetch a versioned audit HMAC key from AWS Secrets Manager.

    Secret: governium-{env}/audit-hmac-key/{version}
    JSON body: {"key": "<base64-encoded 32-byte key>"}

    DEC-020: Fail closed. If this fails for ANY reason (network, permissions,
    missing secret, malformed JSON, malformed base64), raise RuntimeError.
    The Lambda must not start serving requests without a valid HMAC key.
    """
    import base64
    import boto3

    secret_name = f"governium-{ENVIRONMENT}/audit-hmac-key/{version}"
    try:
        client = boto3.client("secretsmanager", region_name=AWS_REGION)
        response = client.get_secret_value(SecretId=secret_name)
        secret = json.loads(response["SecretString"])
        return base64.b64decode(secret["key"])
    except Exception as e:
        logger.error("Failed to fetch secret '%s' from Secrets Manager: %s", secret_name, e)
        raise RuntimeError(
            f"Failed to fetch audit HMAC key from Secrets Manager (secret: {secret_name}). "
            f"Lambda cannot start without a valid audit HMAC key. Error: {e}"
        ) from e


def _load_audit_hmac_key_from_env() -> bytes:
    """
    Load audit HMAC key from AUDIT_HMAC_KEY env var (local mode only).

    The env var holds a base64-encoded byte string. Returns raw bytes.
    Raises RuntimeError if the env var is missing or empty — never
    auto-generates a key.
    """
    import base64

    raw = os.environ.get("AUDIT_HMAC_KEY", "")
    if not raw:
        raise RuntimeError(
            "AUDIT_HMAC_KEY not set in environment. "
            "Generate a key with `python -c \"import secrets, base64; "
            "print(base64.b64encode(secrets.token_bytes(32)).decode())\"` "
            "and add it to your .env file. "
            "Auto-generation is intentionally disabled — a silent random "
            "key would produce audit records no future verifier could validate."
        )
    try:
        return base64.b64decode(raw)
    except Exception as e:
        raise RuntimeError(
            f"AUDIT_HMAC_KEY is not valid base64. Error: {e}"
        ) from e


# ============================================================
# External-cache HMAC key — Secrets Manager integration (DEC-042)
# ============================================================
# Parallel to get_audit_hmac_key() above. The external-search cache
# uses a SEPARATE HMAC key from the audit trail so a leak of one does
# not compromise the other (blast-radius reduction, DEC-042).
#
# Key storage:
#   Lambda mode: governium-{env}/external-cache-hmac-key/{version}
#   Local mode:  EXTERNAL_CACHE_HMAC_KEY env var (base64)
#
# Fail-closed (DEC-020):
#   No fallback. No auto-generated random key. A missing key raises
#   RuntimeError so the router degrades to all_providers_failed rather
#   than writing unsigned cache entries that a future read would reject.
# ============================================================

_cached_external_cache_hmac_key = None


def get_external_cache_hmac_key() -> bytes:
    """
    Return the active external-cache HMAC key as raw bytes.

    Local mode:  reads EXTERNAL_CACHE_HMAC_KEY (base64) from environment.
    Lambda mode: fetches from Secrets Manager on first call, caches thereafter.

    Raises RuntimeError in lambda mode if Secrets Manager is unreachable
    (DEC-020). Raises RuntimeError in local mode if the env var is
    unset — never auto-generates a key.
    """
    global _cached_external_cache_hmac_key
    if _cached_external_cache_hmac_key is not None:
        return _cached_external_cache_hmac_key

    if RUNTIME == "lambda":
        _cached_external_cache_hmac_key = _fetch_external_cache_hmac_key_from_sm(
            EXTERNAL_CACHE_HMAC_KEY_VERSION
        )
    else:
        _cached_external_cache_hmac_key = _load_external_cache_hmac_key_from_env()

    return _cached_external_cache_hmac_key


def get_external_cache_hmac_key_for_version(version: str) -> bytes:
    """
    Return a specific historical version of the external-cache HMAC key.

    Verifier path for cache entries written under an old key version.
    Mirrors get_audit_hmac_key_for_version(). Does NOT use the cache —
    each version has distinct bytes.

    Raises RuntimeError on any failure (fail closed, DEC-020).
    """
    if RUNTIME == "lambda":
        return _fetch_external_cache_hmac_key_from_sm(version)

    if version != EXTERNAL_CACHE_HMAC_KEY_VERSION:
        raise RuntimeError(
            f"Local mode cannot verify external-cache entries signed "
            f"with key version '{version}' — only the active version "
            f"'{EXTERNAL_CACHE_HMAC_KEY_VERSION}' is available via "
            f"EXTERNAL_CACHE_HMAC_KEY env var. Run verification in "
            f"lambda mode against Secrets Manager."
        )
    return _load_external_cache_hmac_key_from_env()


def _fetch_external_cache_hmac_key_from_sm(version: str) -> bytes:
    """
    Fetch a versioned external-cache HMAC key from AWS Secrets Manager.

    Secret: governium-{env}/external-cache-hmac-key/{version}
    JSON body: {"key": "<base64-encoded 32-byte key>"}

    DEC-020: Fail closed.
    """
    import base64
    import boto3

    secret_name = f"governium-{ENVIRONMENT}/external-cache-hmac-key/{version}"
    try:
        client = boto3.client("secretsmanager", region_name=AWS_REGION)
        response = client.get_secret_value(SecretId=secret_name)
        secret = json.loads(response["SecretString"])
        return base64.b64decode(secret["key"])
    except Exception as e:
        logger.error(
            "Failed to fetch secret '%s' from Secrets Manager: %s",
            secret_name, e,
        )
        raise RuntimeError(
            f"Failed to fetch external-cache HMAC key from Secrets "
            f"Manager (secret: {secret_name}). External search cannot "
            f"sign or verify cache entries. Error: {e}"
        ) from e


def _load_external_cache_hmac_key_from_env() -> bytes:
    """
    Load external-cache HMAC key from EXTERNAL_CACHE_HMAC_KEY env var
    (local mode only). Same base64 convention as AUDIT_HMAC_KEY.
    Raises RuntimeError on missing / malformed input — fail closed.
    """
    import base64

    raw = os.environ.get("EXTERNAL_CACHE_HMAC_KEY", "")
    if not raw:
        raise RuntimeError(
            "EXTERNAL_CACHE_HMAC_KEY not set in environment. "
            "Generate a key with `python -c \"import secrets, base64; "
            "print(base64.b64encode(secrets.token_bytes(32)).decode())\"` "
            "and add it to your .env file. "
            "Auto-generation is intentionally disabled (DEC-020) — a "
            "silent random key would produce cache entries no future "
            "verifier could validate."
        )
    try:
        return base64.b64decode(raw)
    except Exception as e:
        raise RuntimeError(
            f"EXTERNAL_CACHE_HMAC_KEY is not valid base64. Error: {e}"
        ) from e


# ============================================================
# Shared LLM client factories
# Eliminates duplicate _get_client() in agent.py, reranker.py, orchestrator.py.
# Thread-safe with double-checked locking for Lambda concurrency.
#
# Two clients live here side-by-side:
#
#   get_bedrock_client()   — ACTIVE path (ADR #15, LLM_PROVIDER="bedrock")
#                            boto3 bedrock-runtime in eu-central-1.
#                            IAM auth, no API key. Call sites do NOT import
#                            this directly — they go through
#                            contract_agent.llm_client.invoke().
#
#   get_anthropic_client() — DORMANT fallback (LLM_PROVIDER="anthropic")
#                            Kept in place so the killswitch is ready
#                            without a code change if Bedrock has an
#                            incident. Maintenance cost: keep the
#                            anthropic package in requirements.txt and
#                            the governium-{env}/anthropic-api-key secret
#                            provisioned. get_api_key() above is part of
#                            this dormant path for the same reason.
#
# Neither factory is called from call sites — everything flows through
# contract_agent.llm_client.invoke(), which picks the right client
# based on LLM_PROVIDER and normalises the response shape.
# ============================================================

import threading

_anthropic_client = None
_anthropic_lock = threading.Lock()

_bedrock_client = None
_bedrock_lock = threading.Lock()


def get_bedrock_client():
    """
    Return shared boto3 bedrock-runtime client for eu-central-1.

    Thread-safe, cached for Lambda warm starts. Fail-closed (DEC-020): if
    the client cannot be built (missing creds, missing region, boto3
    import failure) this raises RuntimeError. The caller must NOT silently
    fall back to Anthropic — the killswitch is an explicit LLM_PROVIDER
    flip, not an on-error fallback.
    """
    global _bedrock_client
    if _bedrock_client is not None:
        return _bedrock_client
    with _bedrock_lock:
        if _bedrock_client is None:
            try:
                import boto3
                _bedrock_client = boto3.client(
                    "bedrock-runtime", region_name=AWS_REGION
                )
            except Exception as e:
                logger.error("Failed to build Bedrock client: %s", e)
                raise RuntimeError(
                    f"Failed to build Bedrock runtime client in region "
                    f"{AWS_REGION}. Lambda cannot invoke LLM. Error: {e}"
                ) from e
    return _bedrock_client


def get_anthropic_client():
    """
    Return shared Anthropic client. Thread-safe, cached for Lambda warm starts.

    DORMANT path — used only when LLM_PROVIDER="anthropic" (killswitch).
    The primary LLM path is Bedrock via get_bedrock_client() above. This
    function, together with get_api_key() and the
    governium-{env}/anthropic-api-key Secrets Manager secret, is kept
    on so the killswitch can flip without a code change.
    """
    global _anthropic_client
    if _anthropic_client is not None:
        return _anthropic_client
    with _anthropic_lock:
        if _anthropic_client is None:
            import anthropic
            _anthropic_client = anthropic.Anthropic(api_key=get_api_key())
    return _anthropic_client


# ============================================================
# Utility functions
# ============================================================

def today_iso():
    return datetime.now().date().isoformat()


def today_bg():
    return datetime.now().date().strftime("%d.%m.%Y")
