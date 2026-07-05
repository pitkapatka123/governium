"""
Tests for contract_agent/config.py — production configuration module.

Run from project root:
    python -m pytest tests/test_config.py -v

What these tests verify:
    - Local mode reads API key from environment/dotenv, uses local defaults
    - Lambda mode reads API key from Secrets Manager (mocked boto3)
    - Secrets Manager failure raises RuntimeError, never falls back (ADR #9)
    - Model strings are pinned constants, not overridable by env vars (#76)
    - Resource names interpolate {env} correctly for dev/staging/prod
    - EFS mount path differs between local and lambda modes
    - API key is cached after first fetch (cold-start optimization)
    - Utility functions (today_iso, today_bg) remain functional
"""

import os
import json
import importlib
import pytest
from unittest.mock import patch, MagicMock


def _reload_config(**env_overrides):
    """
    Reload the config module with specific environment variables.
    Removes RUNTIME/ENVIRONMENT/resource overrides not explicitly provided
    to ensure clean defaults.
    """
    import contract_agent.config as cfg

    # Build a clean env: start from current, apply overrides
    clean_env = {k: v for k, v in os.environ.items()}
    # Remove config keys so defaults take effect unless overridden
    for key in ["RUNTIME", "ENVIRONMENT", "DYNAMODB_TABLE", "S3_BUCKET",
                "SQS_QUEUE_URL", "CHROMADB_PATH", "COGNITO_USER_POOL_ID",
                "COGNITO_CLIENT_ID", "LOG_LEVEL", "PII_TABLE"]:
        clean_env.pop(key, None)
    clean_env.update(env_overrides)

    with patch.dict(os.environ, clean_env, clear=True):
        cfg._cached_api_key = None
        importlib.reload(cfg)
        return cfg


# =============================================================
# Local mode
# =============================================================

class TestLocalMode:
    """Tests for RUNTIME=local (development) mode."""

    def test_local_mode_is_default(self):
        """RUNTIME defaults to 'local' when the env var is not set.
        Contract: a developer cloning the repo and running without any
        env setup gets local mode, not a broken Lambda attempt."""
        cfg = _reload_config()
        assert cfg.RUNTIME == "local"

    def test_local_mode_api_key_from_env(self):
        """In local mode, get_api_key() reads ANTHROPIC_API_KEY from environment.
        Contract: local development uses .env / shell env for the API key,
        not Secrets Manager (which requires AWS credentials)."""
        cfg = _reload_config(RUNTIME="local")
        cfg._cached_api_key = None
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-test-local-key"}):
            key = cfg.get_api_key()
        assert key == "sk-test-local-key"

    def test_local_mode_default_environment(self):
        """ENVIRONMENT defaults to 'dev' when not set.
        Contract: local development points to dev resources by default."""
        cfg = _reload_config(RUNTIME="local")
        assert cfg.ENVIRONMENT == "dev"

    def test_local_mode_efs_path(self):
        """Local mode uses ./vector_store for ChromaDB.
        Contract: EFS is not available on dev machines. The local directory
        mimics the same ChromaDB layout for development parity."""
        cfg = _reload_config(RUNTIME="local")
        assert cfg.CHROMADB_PATH == "./vector_store"


# =============================================================
# Lambda mode
# =============================================================

class TestLambdaMode:
    """Tests for RUNTIME=lambda (production) mode."""

    def test_lambda_mode_api_key_from_secrets_manager(self):
        """In lambda mode, get_api_key() fetches from Secrets Manager and parses JSON.
        Contract (DEC-001): production API key comes from Secrets Manager,
        never from env var. Secrets Manager provides encryption, rotation,
        and audit trail that env vars lack."""
        cfg = _reload_config(RUNTIME="lambda", ENVIRONMENT="dev")

        mock_client = MagicMock()
        mock_client.get_secret_value.return_value = {
            "SecretString": json.dumps({"api_key": "sk-ant-prod-key-123"})
        }

        with patch("boto3.client", return_value=mock_client):
            key = cfg.get_api_key()

        assert key == "sk-ant-prod-key-123"
        mock_client.get_secret_value.assert_called_once_with(
            SecretId="governium-dev/anthropic-api-key"
        )

    def test_lambda_mode_secret_name_uses_environment(self):
        """Secret name follows governium-{env}/anthropic-api-key pattern.
        Contract: each environment has its own secret so staging/prod
        keys are never mixed."""
        cfg = _reload_config(RUNTIME="lambda", ENVIRONMENT="staging")

        mock_client = MagicMock()
        mock_client.get_secret_value.return_value = {
            "SecretString": json.dumps({"api_key": "sk-ant-staging"})
        }

        with patch("boto3.client", return_value=mock_client):
            cfg.get_api_key()

        mock_client.get_secret_value.assert_called_once_with(
            SecretId="governium-staging/anthropic-api-key"
        )

    def test_lambda_mode_api_key_cached(self):
        """API key is fetched once from Secrets Manager and cached.
        Contract: cold-start optimization — Secrets Manager adds ~100ms
        latency. Fetch once, reuse across warm invocations."""
        cfg = _reload_config(RUNTIME="lambda", ENVIRONMENT="dev")

        mock_client = MagicMock()
        mock_client.get_secret_value.return_value = {
            "SecretString": json.dumps({"api_key": "sk-ant-cached"})
        }

        with patch("boto3.client", return_value=mock_client):
            key1 = cfg.get_api_key()
            key2 = cfg.get_api_key()

        assert key1 == key2 == "sk-ant-cached"
        # Secrets Manager should only be called once, not per invocation
        assert mock_client.get_secret_value.call_count == 1

    def test_lambda_mode_efs_path(self):
        """Lambda mode uses /mnt/efs/chromadb (EFS single-access-point mount).
        Contract (DEC-063 pending — Option X): Lambda mounts EFS at /mnt/efs
        via a root access point (fs-06a406f43ed80e87b). ChromaDB persists
        vectors under /mnt/efs/chromadb/; spaCy models live under
        /mnt/efs/models/spacy/. Prior topology scoped the access point to
        /chromadb and mounted at /mnt/chromadb; Option X consolidates."""
        cfg = _reload_config(RUNTIME="lambda")
        assert cfg.CHROMADB_PATH == "/mnt/efs/chromadb"

    def test_lambda_mode_region_hardcoded(self):
        """AWS region is always eu-central-1.
        Contract: data residency requirement — all infra is in eu-central-1."""
        cfg = _reload_config(RUNTIME="lambda")
        assert cfg.AWS_REGION == "eu-central-1"


# =============================================================
# Secrets Manager failure — fail closed (ADR #9)
# =============================================================

class TestSecretsManagerFailure:
    """Tests for fail-closed behavior when Secrets Manager is unreachable."""

    def test_secrets_manager_error_raises_exception(self):
        """If Secrets Manager call fails, raise RuntimeError.
        Contract (ADR #9): a Lambda that silently uses a stale or missing
        key is worse than a Lambda that fails loudly. Fail closed."""
        cfg = _reload_config(RUNTIME="lambda", ENVIRONMENT="dev")

        mock_client = MagicMock()
        mock_client.get_secret_value.side_effect = Exception("AccessDeniedException")

        with patch("boto3.client", return_value=mock_client):
            with pytest.raises(RuntimeError, match="Failed to fetch API key"):
                cfg.get_api_key()

    def test_secrets_manager_error_does_not_fallback_to_env(self):
        """Even if ANTHROPIC_API_KEY is in the environment, lambda mode
        must NOT use it when Secrets Manager fails.
        Contract (DEC-001 + ADR #9): env var fallback would defeat the
        purpose of Secrets Manager and mask infrastructure issues."""
        cfg = _reload_config(RUNTIME="lambda", ENVIRONMENT="dev")

        mock_client = MagicMock()
        mock_client.get_secret_value.side_effect = Exception("Timeout")

        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-env-fallback"}):
            with patch("boto3.client", return_value=mock_client):
                with pytest.raises(RuntimeError):
                    cfg.get_api_key()

    def test_malformed_secret_json_raises_exception(self):
        """If Secrets Manager returns invalid JSON, raise RuntimeError.
        Contract: garbage data in the secret is an infrastructure issue
        that must be surfaced, not swallowed."""
        cfg = _reload_config(RUNTIME="lambda", ENVIRONMENT="dev")

        mock_client = MagicMock()
        mock_client.get_secret_value.return_value = {
            "SecretString": "not-valid-json"
        }

        with patch("boto3.client", return_value=mock_client):
            with pytest.raises(RuntimeError):
                cfg.get_api_key()

    def test_missing_api_key_field_raises_exception(self):
        """If secret JSON is valid but missing 'api_key' field, raise RuntimeError.
        Contract: the secret must have the exact expected structure."""
        cfg = _reload_config(RUNTIME="lambda", ENVIRONMENT="dev")

        mock_client = MagicMock()
        mock_client.get_secret_value.return_value = {
            "SecretString": json.dumps({"wrong_field": "value"})
        }

        with patch("boto3.client", return_value=mock_client):
            with pytest.raises(RuntimeError):
                cfg.get_api_key()


# =============================================================
# Model constants (compliance #76)
# =============================================================

class TestModelConstants:
    """Tests for pinned model strings that must not be overridable.

    After ADR #15 the primary MAIN_MODEL / CLASSIFIER_MODEL constants use
    AWS Bedrock EU cross-region inference profile identifiers. The
    dormant MAIN_MODEL_ANTHROPIC / CLASSIFIER_MODEL_ANTHROPIC constants
    hold the direct-Anthropic model IDs for the killswitch path.
    """

    def test_main_model_is_pinned_to_bedrock_eu_profile(self):
        """MAIN_MODEL must be the Bedrock EU inference profile for Opus 4.6.
        Contract (compliance #76, ADR #15): the audit trail needs a
        deterministic model version. The EU profile id routes Opus 4.6
        to 6 EU destination regions only (Schrems II)."""
        cfg = _reload_config()
        assert cfg.MAIN_MODEL == "eu.anthropic.claude-opus-4-6-v1"

    def test_classifier_model_is_pinned_to_bedrock_eu_profile(self):
        """CLASSIFIER_MODEL must be the Bedrock EU inference profile for
        Sonnet 4.6. ADR #4: Sonnet for classification/reranking. The
        Sonnet profile id intentionally has no `-v1` suffix (AWS
        convention — see AWS Bedrock inference profile docs)."""
        cfg = _reload_config()
        assert cfg.CLASSIFIER_MODEL == "eu.anthropic.claude-sonnet-4-6"

    def test_main_model_anthropic_fallback_is_pinned(self):
        """MAIN_MODEL_ANTHROPIC is the dormant killswitch fallback.
        Contract (ADR #15): LLM_PROVIDER=anthropic flips invoke() to
        the direct Anthropic SDK path with these IDs. Must be kept
        current so the killswitch is ready without a code change."""
        cfg = _reload_config()
        assert cfg.MAIN_MODEL_ANTHROPIC == "claude-opus-4-6"

    def test_classifier_model_anthropic_fallback_is_pinned(self):
        """CLASSIFIER_MODEL_ANTHROPIC is the dormant killswitch fallback
        for the classifier. Updated from a stale 4.0 string that predated
        Sonnet 4.6."""
        cfg = _reload_config()
        assert cfg.CLASSIFIER_MODEL_ANTHROPIC == "claude-sonnet-4-6"

    def test_main_model_not_overridable_by_env(self):
        """Setting MAIN_MODEL env var must NOT change the constant.
        Contract (compliance #76, DEC-021): a silent model swap via env
        var bypasses code review and could alter compliance behavior.
        Only LLM_PROVIDER (see TestLLMProvider) may be overridden."""
        cfg = _reload_config(MAIN_MODEL="claude-haiku-4-5-20251001")
        assert cfg.MAIN_MODEL == "eu.anthropic.claude-opus-4-6-v1"

    def test_classifier_model_not_overridable_by_env(self):
        """Setting CLASSIFIER_MODEL env var must NOT change the constant."""
        cfg = _reload_config(CLASSIFIER_MODEL="claude-haiku-4-5-20251001")
        assert cfg.CLASSIFIER_MODEL == "eu.anthropic.claude-sonnet-4-6"


# =============================================================
# LLM_PROVIDER (ADR #15 — Bedrock killswitch)
# =============================================================


class TestLLMProvider:
    """Tests for the LLM_PROVIDER config constant and its env-var override."""

    def test_default_provider_is_bedrock(self):
        """LLM_PROVIDER defaults to 'bedrock' when the env var is not set.
        Contract (ADR #15): production routes LLM traffic through AWS
        Bedrock in eu-central-1. The direct Anthropic path is dormant."""
        cfg = _reload_config()
        assert cfg.LLM_PROVIDER == "bedrock"

    def test_provider_env_override_to_anthropic(self):
        """Setting LLM_PROVIDER=anthropic flips to the dormant killswitch.
        Contract (ADR #15): an admin flip of this env var must swap
        providers without a code change or Lambda redeploy."""
        cfg = _reload_config(LLM_PROVIDER="anthropic")
        assert cfg.LLM_PROVIDER == "anthropic"

    def test_provider_env_override_to_bedrock_explicit(self):
        """Explicitly setting LLM_PROVIDER=bedrock still works."""
        cfg = _reload_config(LLM_PROVIDER="bedrock")
        assert cfg.LLM_PROVIDER == "bedrock"


# =============================================================
# Bedrock client factory (ADR #15)
# =============================================================


class TestBedrockClient:
    """Tests for get_bedrock_client — shared boto3 client factory."""

    def test_bedrock_client_uses_eu_central_1(self, monkeypatch):
        """get_bedrock_client() passes region_name=eu-central-1 to boto3.
        Contract (ADR #15): the client must target eu-central-1 for data
        residency. The EU inference profiles route to 6 EU regions only."""
        cfg = _reload_config()
        # Reset the cached client via monkeypatch so the next test inherits
        # a clean state even if this one raises mid-flight.
        monkeypatch.setattr(cfg, "_bedrock_client", None)
        fake_client = MagicMock()
        with patch("boto3.client", return_value=fake_client) as mock_boto:
            result = cfg.get_bedrock_client()
        assert result is fake_client
        mock_boto.assert_called_once_with(
            "bedrock-runtime", region_name="eu-central-1"
        )

    def test_bedrock_client_is_cached(self, monkeypatch):
        """get_bedrock_client() caches the boto3 client across calls.
        Contract: cold-start optimisation — building the client adds
        noticeable latency. One per Lambda container is enough."""
        cfg = _reload_config()
        monkeypatch.setattr(cfg, "_bedrock_client", None)
        fake_client = MagicMock()
        with patch("boto3.client", return_value=fake_client) as mock_boto:
            c1 = cfg.get_bedrock_client()
            c2 = cfg.get_bedrock_client()
        assert c1 is c2 is fake_client
        assert mock_boto.call_count == 1

    def test_bedrock_client_fail_closed_on_build_error(self, monkeypatch):
        """If boto3.client raises, get_bedrock_client() raises RuntimeError.
        Contract (DEC-020): fail closed. The killswitch to Anthropic is
        an explicit LLM_PROVIDER flip, never an on-error fallback."""
        cfg = _reload_config()
        monkeypatch.setattr(cfg, "_bedrock_client", None)
        with patch("boto3.client", side_effect=Exception("no credentials")):
            with pytest.raises(RuntimeError, match="Failed to build Bedrock"):
                cfg.get_bedrock_client()


# =============================================================
# Resource name interpolation
# =============================================================

class TestResourceNames:
    """Tests for {env} interpolation in AWS resource names."""

    @pytest.mark.parametrize("env", ["dev", "staging", "prod"])
    def test_dynamodb_table_interpolation(self, env):
        """DynamoDB table follows governium-{env}-tenant-data pattern.
        Contract: Terraform creates tables with this naming convention.
        Config must match or Lambda can't find its table."""
        cfg = _reload_config(ENVIRONMENT=env)
        assert cfg.DYNAMODB_TABLE == f"governium-{env}-tenant-data"

    @pytest.mark.parametrize("env", ["dev", "staging", "prod"])
    def test_s3_bucket_interpolation(self, env):
        """S3 bucket follows governium-{env}-documents-{account_id} pattern.
        Contract: account ID suffix ensures global uniqueness."""
        cfg = _reload_config(ENVIRONMENT=env)
        assert cfg.S3_BUCKET == f"governium-{env}-documents-538661800137"

    def test_sqs_queue_url_no_default(self):
        """SQS_QUEUE_URL has no default — it's a Lambda env var only.
        Contract: local mode doesn't use SQS. The URL contains account ID
        and region, so a default would be misleading."""
        cfg = _reload_config(RUNTIME="local")
        assert cfg.SQS_QUEUE_URL is None

    def test_cognito_ids_no_default(self):
        """Cognito IDs have no defaults — they come from Terraform outputs.
        Contract: Cognito pool/client IDs are generated by AWS, not predictable."""
        cfg = _reload_config(RUNTIME="local")
        assert cfg.COGNITO_USER_POOL_ID is None
        assert cfg.COGNITO_CLIENT_ID is None


# =============================================================
# EFS path — local vs lambda
# =============================================================

class TestEFSPath:
    """Tests for EFS mount path varying by runtime mode."""

    def test_efs_local_vs_lambda(self):
        """EFS path must differ between modes.
        Contract: Lambda uses EFS mount, local dev uses project directory.
        Same ChromaDB layout, different mount points."""
        cfg_local = _reload_config(RUNTIME="local")
        local_path = cfg_local.CHROMADB_PATH

        cfg_lambda = _reload_config(RUNTIME="lambda")
        lambda_path = cfg_lambda.CHROMADB_PATH

        assert local_path == "./vector_store"
        assert lambda_path == "/mnt/efs/chromadb"
        assert local_path != lambda_path

    def test_chromadb_path_env_var_name(self):
        """Backend reads the env var named CHROMADB_PATH.

        Contract (Cycle 1 F03): infrastructure/governium-infra sets
        CHROMADB_PATH as a Lambda env var. Backend must read that
        exact name — not EFS_MOUNT_PATH — or the infra → app contract
        breaks at cold start. If this test fails because someone
        renamed the env var, coordinate with the infra engineer
        before landing."""
        cfg = _reload_config(RUNTIME="lambda", CHROMADB_PATH="/mnt/custom")
        assert cfg.CHROMADB_PATH == "/mnt/custom"

    def test_chromadb_client_initialization_uses_efs_path(self, monkeypatch):
        """handler._get_chromadb_client() is invoked with the value of
        config.CHROMADB_PATH when the erasure path deletes chunks.

        Contract (Cycle 1 T03): the handler call site must actually
        READ config.CHROMADB_PATH at call time — not bake a hardcoded
        path. This wire test monkeypatches chromadb.PersistentClient
        and asserts it was called with exactly the config value.
        Regression guard for the rename from EFS_MOUNT_PATH →
        CHROMADB_PATH."""
        cfg = _reload_config(RUNTIME="lambda", CHROMADB_PATH="/mnt/efs/chromadb")
        # Force handler to pick up the reloaded config constant
        import contract_agent.handler as handler
        importlib.reload(handler)

        fake_client = MagicMock()
        fake_module = MagicMock()
        fake_module.PersistentClient.return_value = fake_client

        # _get_chromadb_client imports chromadb inside the function
        # body, so monkeypatch sys.modules BEFORE the call.
        import sys
        monkeypatch.setitem(sys.modules, "chromadb", fake_module)

        result = handler._get_chromadb_client(handler.CHROMADB_PATH)

        assert result is fake_client
        fake_module.PersistentClient.assert_called_once_with(
            path="/mnt/efs/chromadb"
        )
        # And the module-level handler symbol must be the same object
        # as config.CHROMADB_PATH — not a stale copy.
        assert handler.CHROMADB_PATH == cfg.CHROMADB_PATH


# =============================================================
# Utility functions
# =============================================================

class TestUtilityFunctions:
    """Tests for date utility functions (must remain unchanged)."""

    def test_today_iso_format(self):
        """today_iso() returns YYYY-MM-DD format.
        Contract: used in audit records and deadline calculations."""
        from contract_agent.config import today_iso
        result = today_iso()
        assert len(result) == 10
        assert result[4] == "-" and result[7] == "-"

    def test_today_bg_format(self):
        """today_bg() returns DD.MM.YYYY format.
        Contract: Bulgarian date convention used in bilingual notices."""
        from contract_agent.config import today_bg
        result = today_bg()
        assert len(result) == 10
        assert result[2] == "." and result[5] == "."


# =============================================================
# PII table constant (Phase 2, compliance #19)
# =============================================================

class TestPIITable:
    """Tests for PII_TABLE constant — separate DynamoDB table for PII mappings."""

    @pytest.mark.parametrize("env", ["dev", "staging", "prod"])
    def test_pii_table_interpolation(self, env):
        """PII table follows governium-{env}-pii-mappings pattern.
        Contract (compliance #19): PII mappings are isolated in a separate
        table for least-privilege access — only the PII module needs it."""
        cfg = _reload_config(ENVIRONMENT=env)
        assert cfg.PII_TABLE == f"governium-{env}-pii-mappings"

    def test_pii_table_default_is_dev(self):
        """PII table defaults to dev environment."""
        cfg = _reload_config()
        assert cfg.PII_TABLE == "governium-dev-pii-mappings"

    def test_pii_table_env_override(self):
        """PII_TABLE can be overridden by env var (for Lambda mode).
        Contract: Terraform may set PII_TABLE as a Lambda env var."""
        cfg = _reload_config(PII_TABLE="custom-pii-table")
        assert cfg.PII_TABLE == "custom-pii-table"


# =============================================================
# Default tenant ID (Phase 2)
# =============================================================

class TestDefaultTenantID:
    """Tests for DEFAULT_TENANT_ID constant."""

    def test_default_tenant_id_value(self):
        """DEFAULT_TENANT_ID must be 'default'.
        Contract: local development and single-tenant mode use this
        as the implicit tenant identifier."""
        cfg = _reload_config()
        assert cfg.DEFAULT_TENANT_ID == "default"

    def test_default_tenant_id_is_string(self):
        """DEFAULT_TENANT_ID must be a string (not None or int)."""
        cfg = _reload_config()
        assert isinstance(cfg.DEFAULT_TENANT_ID, str)


# =============================================================
# Empty API key guard — local mode (C-07)
# =============================================================

class TestEmptyApiKeyGuard:
    """Tests for empty ANTHROPIC_API_KEY raising RuntimeError in local mode."""

    def test_empty_api_key_raises_runtime_error(self):
        """Empty ANTHROPIC_API_KEY in local mode raises RuntimeError.
        Contract (C-07): an empty key would cause cryptic Anthropic API
        errors. Fail early with a clear message instead."""
        cfg = _reload_config(RUNTIME="local")
        cfg._cached_api_key = None
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}, clear=False):
            # Ensure the env var is set but empty
            os.environ["ANTHROPIC_API_KEY"] = ""
            with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY not set"):
                cfg.get_api_key()

    def test_missing_api_key_raises_runtime_error(self):
        """Missing ANTHROPIC_API_KEY env var in local mode raises RuntimeError."""
        cfg = _reload_config(RUNTIME="local")
        cfg._cached_api_key = None
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY not set"):
                cfg.get_api_key()


# =============================================================
# apply_log_level (GOV-68)
# =============================================================

class TestApplyLogLevel:
    """Tests for apply_log_level() — applies LOG_LEVEL to the root logger."""

    def test_apply_log_level_sets_root_info(self):
        """apply_log_level("INFO") sets the root logger's effective level to INFO.
        Contract (AC-1, GOV-68): the function must honour known level names."""
        import logging
        cfg = _reload_config(LOG_LEVEL="INFO")
        result = cfg.apply_log_level("INFO")
        assert result == logging.INFO
        assert logging.getLogger().level == logging.INFO

    def test_apply_log_level_invalid_falls_back_to_info(self):
        """apply_log_level("bogus") falls back to INFO and does not raise.
        Contract (AC-2, GOV-68): unknown level names must not crash the
        Lambda cold-start — fall back silently to INFO."""
        import logging
        cfg = _reload_config(LOG_LEVEL="INFO")
        result = cfg.apply_log_level("bogus")
        assert result == logging.INFO
        assert logging.getLogger().level == logging.INFO

    def test_log_level_applied_on_import(self):
        """Importing contract_agent.config applies LOG_LEVEL to root logger.
        Contract (AC-3, GOV-68): the module-level apply_log_level() call
        must fire at cold start so Lambda does not stay at WARNING default."""
        import logging
        cfg = _reload_config(LOG_LEVEL="INFO")
        assert logging.getLogger().level <= logging.INFO
