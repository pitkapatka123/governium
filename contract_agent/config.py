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

# ---- Model constants (compliance #76) ----
# These are NOT read from env vars. A model change alters output quality,
# compliance posture, and cost. It requires a code change + PR + test.
# ADR #4: Opus for reasoning, Sonnet for classification/reranking.
MAIN_MODEL = "claude-opus-4-6"
CLASSIFIER_MODEL = "claude-sonnet-4-20250514"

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

# ---- Default tenant ID for local development ----
DEFAULT_TENANT_ID = "default"

# ---- EFS / vector store path ----
# In Lambda: EFS access point mounted at /mnt/chromadb (fs-06a406f43ed80e87b).
# Locally: ./vector_store directory in the project root.
# WHY different: EFS is not available on dev machines. The local vector_store
# directory mimics the same ChromaDB layout for development parity.
EFS_MOUNT_PATH = os.environ.get(
    "EFS_MOUNT_PATH",
    "/mnt/chromadb" if RUNTIME == "lambda" else "./vector_store"
)

# ---- Logging ----
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")

# ---- S3 client config (Sonar S7618: explicit timeouts for Lambda) ----
from botocore.config import Config as BotoConfig
S3_CLIENT_CONFIG = BotoConfig(connect_timeout=5, read_timeout=30, retries={"max_attempts": 2})


# ============================================================
# API Key — Secrets Manager integration
# ============================================================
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
# Shared Anthropic client factory
# Eliminates duplicate _get_client() in agent.py, reranker.py, orchestrator.py
# Thread-safe with double-checked locking for Lambda concurrency.
# ============================================================

import threading

_anthropic_client = None
_anthropic_lock = threading.Lock()


def get_anthropic_client():
    """Return shared Anthropic client. Thread-safe, cached for Lambda warm starts."""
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
