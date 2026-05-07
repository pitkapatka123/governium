"""
Tests for Lambda Authorizer (contract_agent/auth.py).

Uses real RSA key fixtures for JWT signing/verification.
No moto needed — the authorizer doesn't touch AWS services directly.

Run from project root:
    python -m pytest tests/test_auth.py -v
"""

import os
import json
import time
import pytest
from unittest.mock import patch, MagicMock

# Generate RSA key pair for test JWTs
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.backends import default_backend
import jwt as pyjwt
from jwt import algorithms as jwt_algorithms


# ---- Test RSA key fixtures ----

_TEST_PRIVATE_KEY = rsa.generate_private_key(
    public_exponent=65537,
    key_size=2048,
    backend=default_backend(),
)
_TEST_PUBLIC_KEY = _TEST_PRIVATE_KEY.public_key()

# Second key pair for invalid-signature tests
_WRONG_PRIVATE_KEY = rsa.generate_private_key(
    public_exponent=65537,
    key_size=2048,
    backend=default_backend(),
)

_TEST_KID = "test-key-1"
_TEST_POOL_ID = "eu-central-1_TestPool"
_TEST_CLIENT_ID = "test-client-id-abc123"
_TEST_REGION = "eu-central-1"
_TEST_ISSUER = f"https://cognito-idp.{_TEST_REGION}.amazonaws.com/{_TEST_POOL_ID}"


def _build_jwks():
    """Build a JWKS JSON dict from the test public key."""
    # Export public key numbers for JWK
    pub_numbers = _TEST_PUBLIC_KEY.public_numbers()

    def _int_to_base64url(n, length=None):
        import base64
        b = n.to_bytes((n.bit_length() + 7) // 8, byteorder='big')
        if length and len(b) < length:
            b = b'\x00' * (length - len(b)) + b
        return base64.urlsafe_b64encode(b).rstrip(b'=').decode('ascii')

    return {
        "keys": [{
            "kty": "RSA",
            "kid": _TEST_KID,
            "use": "sig",
            "alg": "RS256",
            "n": _int_to_base64url(pub_numbers.n),
            "e": _int_to_base64url(pub_numbers.e),
        }]
    }


def _make_token(claims=None, private_key=None, headers=None):
    """Sign a JWT with the test private key."""
    if private_key is None:
        private_key = _TEST_PRIVATE_KEY
    if headers is None:
        headers = {"kid": _TEST_KID}

    default_claims = {
        "sub": "user-uuid-123",
        "iss": _TEST_ISSUER,
        "aud": _TEST_CLIENT_ID,
        "exp": int(time.time()) + 3600,
        "iat": int(time.time()),
        "token_use": "id",
        "custom:tenant_id": "tenant_abc",
        "cognito:groups": ["engineer"],
    }
    if claims:
        default_claims.update(claims)

    return pyjwt.encode(
        default_claims,
        private_key,
        algorithm="RS256",
        headers=headers,
    )


def _make_event(token=None, method_arn=None, expected_tenant_id="tenant_abc",
                header_name="Authorization", include_stage_vars=True,
                stage_vars_override=None):
    """
    Build a Lambda Authorizer REQUEST-type event.

    REQUEST authorizer shape per AWS docs:
        {
            "type": "REQUEST",
            "methodArn": "...",
            "headers": {"Authorization": "Bearer ...", ...},
            "stageVariables": {"expected_tenant_id": "...", ...},
            "requestContext": {...}, "path": "...", "httpMethod": "..."
        }

    Args:
        token: JWT string (no "Bearer " prefix). If None, header is omitted.
        method_arn: API Gateway method ARN.
        expected_tenant_id: Value for stageVariables.expected_tenant_id.
            Defaults to "tenant_abc" (the default JWT custom:tenant_id), so
            the positive path matches without callers having to set it.
        header_name: Name of the Authorization header (used for case-insensitive
            tests — "authorization", "AUTHORIZATION", etc.).
        include_stage_vars: If False, omit stageVariables entirely.
        stage_vars_override: If provided, replaces the entire stageVariables dict.
    """
    if method_arn is None:
        method_arn = "arn:aws:execute-api:eu-central-1:538661800137:abc123/prod/GET/chat"
    event = {
        "type": "REQUEST",
        "methodArn": method_arn,
        "headers": {},
    }
    if token is not None:
        event["headers"][header_name] = f"Bearer {token}"
    if stage_vars_override is not None:
        event["stageVariables"] = stage_vars_override
    elif include_stage_vars:
        event["stageVariables"] = {"expected_tenant_id": expected_tenant_id}
    return event


@pytest.fixture(autouse=True)
def _reset_auth_module():
    """Reset module-level state between tests."""
    import contract_agent.auth as auth_mod
    auth_mod._jwks_client = None
    # Set env vars for the module
    with patch.dict(os.environ, {
        "COGNITO_USER_POOL_ID": _TEST_POOL_ID,
        "COGNITO_CLIENT_ID": _TEST_CLIENT_ID,
        "AWS_REGION": _TEST_REGION,
    }):
        # Re-derive module-level constants from patched env
        auth_mod._COGNITO_USER_POOL_ID = _TEST_POOL_ID
        auth_mod._COGNITO_CLIENT_ID = _TEST_CLIENT_ID
        auth_mod._AWS_REGION = _TEST_REGION
        auth_mod._COGNITO_ISSUER = _TEST_ISSUER
        auth_mod._JWKS_URL = f"{_TEST_ISSUER}/.well-known/jwks.json"
        yield


@pytest.fixture
def mock_jwks():
    """Mock the JWKS client to return our test public key."""
    mock_client = MagicMock()
    mock_signing_key = MagicMock()
    mock_signing_key.key = _TEST_PUBLIC_KEY
    mock_client.get_signing_key_from_jwt.return_value = mock_signing_key

    with patch("contract_agent.auth._get_jwks_client", return_value=mock_client):
        yield mock_client


# =============================================================
# Token validation tests
# =============================================================


class TestValidToken:
    """Tests for successful JWT validation."""

    def test_valid_token_returns_allow_policy(self, mock_jwks):
        """A valid ID token with tenant_id and groups produces an Allow policy."""
        from contract_agent.auth import handler

        token = _make_token()
        event = _make_event(token=token)
        result = handler(event, None)

        assert isinstance(result, dict)
        assert result["principalId"] == "user-uuid-123"
        stmt = result["policyDocument"]["Statement"][0]
        assert stmt["Effect"] == "Allow"
        assert result["context"]["tenant_id"] == "tenant_abc"
        assert result["context"]["role"] == "engineer"

    def test_id_token_accepted(self, mock_jwks):
        """ID tokens (token_use=id) are accepted."""
        from contract_agent.auth import handler

        token = _make_token({"token_use": "id"})
        result = handler(_make_event(token=token), None)
        assert isinstance(result, dict)
        assert result["policyDocument"]["Statement"][0]["Effect"] == "Allow"

    def test_access_token_rejected(self, mock_jwks):
        """Access tokens (token_use=access) are rejected — they lack custom claims."""
        from contract_agent.auth import handler

        token = _make_token({"token_use": "access"})
        result = handler(_make_event(token=token), None)
        assert result == "Unauthorized"


class TestExpiredToken:
    def test_expired_token_returns_unauthorized(self, mock_jwks):
        """Expired JWT returns Unauthorized."""
        from contract_agent.auth import handler

        # Make the mock raise ExpiredSignatureError
        import jwt as _jwt
        mock_jwks.get_signing_key_from_jwt.side_effect = None
        mock_signing_key = MagicMock()
        mock_signing_key.key = _TEST_PUBLIC_KEY
        mock_jwks.get_signing_key_from_jwt.return_value = mock_signing_key

        token = _make_token({"exp": int(time.time()) - 3600})
        result = handler(_make_event(token=token), None)
        assert result == "Unauthorized"


class TestMissingToken:
    def test_missing_bearer_prefix_returns_unauthorized(self, mock_jwks):
        """Token without 'Bearer ' prefix is rejected."""
        from contract_agent.auth import handler

        event = {
            "type": "REQUEST",
            "methodArn": "arn:aws:execute-api:eu-central-1:123:abc/prod/GET/chat",
            "headers": {"Authorization": "eyJhbGciOiJSUzI1NiJ9..."},
            "stageVariables": {"expected_tenant_id": "tenant_abc"},
        }
        result = handler(event, None)
        assert result == "Unauthorized"

    def test_missing_token_returns_unauthorized(self, mock_jwks):
        """No Authorization header returns Unauthorized."""
        from contract_agent.auth import handler

        event = {
            "type": "REQUEST",
            "methodArn": "arn:aws:execute-api:eu-central-1:123:abc/prod/GET/chat",
            "headers": {},
            "stageVariables": {"expected_tenant_id": "tenant_abc"},
        }
        result = handler(event, None)
        assert result == "Unauthorized"


class TestInvalidSignature:
    def test_invalid_signature_returns_unauthorized(self):
        """Token signed with wrong key is rejected."""
        from contract_agent.auth import handler

        # Mock JWKS to return WRONG public key
        mock_client = MagicMock()
        mock_signing_key = MagicMock()
        mock_signing_key.key = _WRONG_PRIVATE_KEY.public_key()
        mock_client.get_signing_key_from_jwt.return_value = mock_signing_key

        with patch("contract_agent.auth._get_jwks_client", return_value=mock_client):
            token = _make_token()  # signed with _TEST_PRIVATE_KEY
            result = handler(_make_event(token=token), None)
            assert result == "Unauthorized"


class TestTenantValidation:
    def test_missing_tenant_id_returns_unauthorized(self, mock_jwks):
        """Token without custom:tenant_id claim is rejected."""
        from contract_agent.auth import handler

        token = _make_token({"custom:tenant_id": ""})
        result = handler(_make_event(token=token), None)
        assert result == "Unauthorized"

    def test_invalid_tenant_id_format_returns_unauthorized(self, mock_jwks):
        """Tenant ID with path traversal characters is rejected."""
        from contract_agent.auth import handler

        token = _make_token({"custom:tenant_id": "../traversal"})
        result = handler(_make_event(token=token), None)
        assert result == "Unauthorized"


class TestRolePriority:
    def test_role_priority_picks_highest(self, mock_jwks):
        """When user has multiple groups, highest-priority role wins."""
        from contract_agent.auth import handler

        token = _make_token({"cognito:groups": ["viewer", "admin", "engineer"]})
        result = handler(_make_event(token=token), None)
        assert result["context"]["role"] == "admin"

    def test_no_groups_defaults_to_viewer(self, mock_jwks):
        """No cognito:groups claim defaults to viewer role."""
        from contract_agent.auth import handler

        token = _make_token({"cognito:groups": []})
        result = handler(_make_event(token=token), None)
        assert result["context"]["role"] == "viewer"

    def test_unknown_groups_defaults_to_viewer(self, mock_jwks):
        """Unrecognized group names default to viewer."""
        from contract_agent.auth import handler

        token = _make_token({"cognito:groups": ["random_group", "another_group"]})
        result = handler(_make_event(token=token), None)
        assert result["context"]["role"] == "viewer"


class TestResourceArnWildcard:
    def test_resource_arn_wildcarded(self, mock_jwks):
        """Method ARN is wildcarded to cover all routes."""
        from contract_agent.auth import handler

        arn = "arn:aws:execute-api:eu-central-1:123:abc123/prod/GET/chat"
        token = _make_token()
        result = handler(_make_event(token=token, method_arn=arn), None)
        resource = result["policyDocument"]["Statement"][0]["Resource"]
        assert resource == "arn:aws:execute-api:eu-central-1:123:abc123/prod/*"
        assert "GET" not in resource
        assert "chat" not in resource


class TestWrongAudience:
    def test_wrong_audience_returns_unauthorized(self, mock_jwks):
        """Token with wrong audience claim is rejected."""
        from contract_agent.auth import handler

        token = _make_token({"aud": "wrong-client-id"})
        result = handler(_make_event(token=token), None)
        assert result == "Unauthorized"


class TestMissingAudience:
    def test_missing_aud_claim_rejected(self, mock_jwks):
        """PF-04: Token without aud claim is rejected.
        Assumption: Cognito ID tokens ALWAYS include aud set to client_id.
        If a pre-token-generation Lambda removes aud, this will reject the user."""
        from contract_agent.auth import handler
        import jwt as pyjwt

        # Build a token WITHOUT the aud claim
        claims = {
            "sub": "user-uuid-123",
            "iss": _TEST_ISSUER,
            "exp": int(time.time()) + 3600,
            "iat": int(time.time()),
            "token_use": "id",
            "custom:tenant_id": "tenant_abc",
            "cognito:groups": ["engineer"],
            # No "aud" key
        }
        token = pyjwt.encode(claims, _TEST_PRIVATE_KEY, algorithm="RS256",
                             headers={"kid": _TEST_KID})
        result = handler(_make_event(token=token), None)
        assert result == "Unauthorized"


class TestWrongIssuer:
    def test_wrong_issuer_returns_unauthorized(self, mock_jwks):
        """Token with wrong issuer is rejected."""
        from contract_agent.auth import handler

        token = _make_token({"iss": "https://evil.example.com"})
        result = handler(_make_event(token=token), None)
        assert result == "Unauthorized"


# =============================================================
# Unit tests for helper functions
# =============================================================


class TestResolveRole:
    def test_empty_list_returns_viewer(self):
        from contract_agent.auth import _resolve_role
        assert _resolve_role([]) == "viewer"

    def test_none_returns_viewer(self):
        from contract_agent.auth import _resolve_role
        assert _resolve_role(None) == "viewer"

    def test_single_known_role(self):
        from contract_agent.auth import _resolve_role
        assert _resolve_role(["pm"]) == "pm"

    def test_priority_order(self):
        from contract_agent.auth import _resolve_role
        assert _resolve_role(["designer", "tech_lead", "viewer"]) == "tech_lead"

    def test_string_groups_defaults_to_viewer(self):
        """C-04: If groups is a string instead of list, default to viewer (not iterate chars)."""
        from contract_agent.auth import _resolve_role
        assert _resolve_role("admin") == "viewer"

    def test_dict_groups_defaults_to_viewer(self):
        """C-04: Non-list types default to viewer."""
        from contract_agent.auth import _resolve_role
        assert _resolve_role({"admin": True}) == "viewer"


class TestWildcardResource:
    def test_standard_arn(self):
        from contract_agent.auth import _wildcard_resource
        arn = "arn:aws:execute-api:eu-central-1:538661800137:abc123/prod/GET/chat/messages"
        assert _wildcard_resource(arn) == "arn:aws:execute-api:eu-central-1:538661800137:abc123/prod/*"

    def test_arn_without_path(self):
        from contract_agent.auth import _wildcard_resource
        arn = "arn:aws:execute-api:eu-central-1:123:abc/stage"
        # Only one slash — edge case
        result = _wildcard_resource(arn)
        assert result.endswith("/*")


class TestBuildPolicy:
    def test_allow_policy_structure(self):
        from contract_agent.auth import _build_policy
        policy = _build_policy("user-123", "Allow", "arn:test/prod/GET/chat",
                               context={"tenant_id": "t1", "role": "admin"})
        assert policy["principalId"] == "user-123"
        assert policy["policyDocument"]["Version"] == "2012-10-17"
        stmt = policy["policyDocument"]["Statement"][0]
        assert stmt["Action"] == "execute-api:Invoke"
        assert stmt["Effect"] == "Allow"
        assert policy["context"]["tenant_id"] == "t1"

    def test_context_values_are_strings(self):
        from contract_agent.auth import _build_policy
        policy = _build_policy("u", "Allow", "arn:test/prod/*",
                               context={"count": 42, "active": True, "name": "test"})
        assert policy["context"]["count"] == 42  # numbers pass through
        assert policy["context"]["active"] is True  # bools pass through
        assert policy["context"]["name"] == "test"


# =============================================================
# REQUEST authorizer — cross-tenant spoof gate (S01 Sprint 1 phase-boundary)
# =============================================================


class TestCrossTenantSpoofGate:
    """
    S01 closure (path A) — cross-tenant spoof must be rejected at the authorizer
    BEFORE Lambda invocation. JWT custom:tenant_id MUST match
    stageVariables.expected_tenant_id (configured per API Gateway stage).

    Closes design `docs/upload-lock-design.md` §7.2 cross-tenant negative test
    (partial — the data-layer IAM scoping test remains a separate Sprint 1 W3 task).
    """

    def test_authorizer_denies_cross_tenant_spoof(self, mock_jwks):
        """
        Cross-tenant attack: user authenticates as tenant-synth-alpha, then
        targets the tenant-synth-beta stage. JWT signature is valid, but
        tenant_id != expected_tenant_id → Deny.
        """
        from contract_agent.auth import handler

        token = _make_token({"custom:tenant_id": "tenant-synth-alpha"})
        event = _make_event(token=token, expected_tenant_id="tenant-synth-beta")
        result = handler(event, None)
        assert result == "Unauthorized", \
            "cross-tenant JWT must be rejected when stage var mismatches"

    def test_matching_tenant_id_allowed(self, mock_jwks):
        """Sanity: when JWT tenant matches stage var, Allow policy returned."""
        from contract_agent.auth import handler

        token = _make_token({"custom:tenant_id": "tenant-synth-alpha"})
        event = _make_event(token=token, expected_tenant_id="tenant-synth-alpha")
        result = handler(event, None)
        assert isinstance(result, dict)
        assert result["policyDocument"]["Statement"][0]["Effect"] == "Allow"
        assert result["context"]["tenant_id"] == "tenant-synth-alpha"

    def test_case_sensitive_tenant_comparison(self, mock_jwks):
        """
        Comparison is strict literal — no normalization, no case-fold.
        tenant-synth-Alpha != tenant-synth-alpha.
        """
        from contract_agent.auth import handler

        token = _make_token({"custom:tenant_id": "tenant-synth-alpha"})
        # Stage var with capital letter — must NOT match.
        # Note: the JWT tenant_id passes _SAFE_TENANT_RE; the stage-var doesn't
        # need to match the regex (it's an external configuration value).
        event = _make_event(token=token, expected_tenant_id="tenant-synth-Alpha")
        result = handler(event, None)
        assert result == "Unauthorized"

    def test_jwt_tenant_substring_of_stage_tenant_denied(self, mock_jwks):
        """
        Defense-in-depth: substring match must NOT pass.
        JWT tenant_id "tenant_a" against stage "tenant_abc" → Deny.
        """
        from contract_agent.auth import handler

        token = _make_token({"custom:tenant_id": "tenant_a"})
        event = _make_event(token=token, expected_tenant_id="tenant_abc")
        result = handler(event, None)
        assert result == "Unauthorized"


class TestMissingAuthorizationHeader:
    """REQUEST authorizer must Deny when Authorization header is absent or malformed."""

    def test_missing_header_dict_denied(self, mock_jwks):
        """No headers key in event → Deny."""
        from contract_agent.auth import handler

        event = {
            "type": "REQUEST",
            "methodArn": "arn:aws:execute-api:eu-central-1:123:abc/prod/GET/chat",
            "stageVariables": {"expected_tenant_id": "tenant_abc"},
        }
        result = handler(event, None)
        assert result == "Unauthorized"

    def test_empty_headers_denied(self, mock_jwks):
        """headers={} → Deny."""
        from contract_agent.auth import handler

        event = {
            "type": "REQUEST",
            "methodArn": "arn:aws:execute-api:eu-central-1:123:abc/prod/GET/chat",
            "headers": {},
            "stageVariables": {"expected_tenant_id": "tenant_abc"},
        }
        result = handler(event, None)
        assert result == "Unauthorized"

    def test_authorization_header_lowercase_accepted(self, mock_jwks):
        """Case-insensitive lookup: lowercase 'authorization' must match."""
        from contract_agent.auth import handler

        token = _make_token()
        event = _make_event(token=token, header_name="authorization")
        result = handler(event, None)
        assert isinstance(result, dict)
        assert result["policyDocument"]["Statement"][0]["Effect"] == "Allow"

    def test_authorization_header_mixed_case_accepted(self, mock_jwks):
        """Case-insensitive lookup: 'AUTHORIZATION' must match."""
        from contract_agent.auth import handler

        token = _make_token()
        event = _make_event(token=token, header_name="AUTHORIZATION")
        result = handler(event, None)
        assert isinstance(result, dict)
        assert result["policyDocument"]["Statement"][0]["Effect"] == "Allow"

    def test_headers_not_dict_denied(self, mock_jwks):
        """headers as string instead of dict → Deny (defensive)."""
        from contract_agent.auth import handler

        event = {
            "type": "REQUEST",
            "methodArn": "arn:aws:execute-api:eu-central-1:123:abc/prod/GET/chat",
            "headers": "not-a-dict",
            "stageVariables": {"expected_tenant_id": "tenant_abc"},
        }
        result = handler(event, None)
        assert result == "Unauthorized"


class TestMissingStageVariables:
    """REQUEST authorizer must Deny when expected_tenant_id stage var is absent."""

    def test_missing_stage_variables_key_denied(self, mock_jwks):
        """No stageVariables key in event → Deny."""
        from contract_agent.auth import handler

        token = _make_token()
        event = _make_event(token=token, include_stage_vars=False)
        # _make_event with include_stage_vars=False omits the key entirely.
        assert "stageVariables" not in event
        result = handler(event, None)
        assert result == "Unauthorized"

    def test_empty_stage_variables_dict_denied(self, mock_jwks):
        """stageVariables={} (no expected_tenant_id) → Deny."""
        from contract_agent.auth import handler

        token = _make_token()
        event = _make_event(token=token, stage_vars_override={})
        result = handler(event, None)
        assert result == "Unauthorized"

    def test_empty_string_expected_tenant_id_denied(self, mock_jwks):
        """expected_tenant_id="" → Deny (treated as missing)."""
        from contract_agent.auth import handler

        token = _make_token()
        event = _make_event(token=token,
                            stage_vars_override={"expected_tenant_id": ""})
        result = handler(event, None)
        assert result == "Unauthorized"

    def test_none_expected_tenant_id_denied(self, mock_jwks):
        """expected_tenant_id=None → Deny."""
        from contract_agent.auth import handler

        token = _make_token()
        event = _make_event(token=token,
                            stage_vars_override={"expected_tenant_id": None})
        result = handler(event, None)
        assert result == "Unauthorized"

    def test_stage_variables_not_dict_denied(self, mock_jwks):
        """stageVariables as string instead of dict → Deny (defensive)."""
        from contract_agent.auth import handler

        token = _make_token()
        event = _make_event(token=token, stage_vars_override="not-a-dict")
        result = handler(event, None)
        assert result == "Unauthorized"


# =============================================================
# Helper-function unit tests (REQUEST authorizer additions)
# =============================================================


class TestGetHeaderCaseInsensitive:
    """Unit tests for _get_header_case_insensitive."""

    def test_exact_case_match(self):
        from contract_agent.auth import _get_header_case_insensitive
        assert _get_header_case_insensitive(
            {"Authorization": "Bearer x"}, "Authorization") == "Bearer x"

    def test_lower_case_match(self):
        from contract_agent.auth import _get_header_case_insensitive
        assert _get_header_case_insensitive(
            {"authorization": "Bearer x"}, "Authorization") == "Bearer x"

    def test_upper_case_match(self):
        from contract_agent.auth import _get_header_case_insensitive
        assert _get_header_case_insensitive(
            {"AUTHORIZATION": "Bearer x"}, "Authorization") == "Bearer x"

    def test_mixed_case_match(self):
        from contract_agent.auth import _get_header_case_insensitive
        assert _get_header_case_insensitive(
            {"AuThOrIzAtIoN": "Bearer x"}, "Authorization") == "Bearer x"

    def test_missing_header_returns_none(self):
        from contract_agent.auth import _get_header_case_insensitive
        assert _get_header_case_insensitive({"X-Other": "foo"}, "Authorization") is None

    def test_none_headers_returns_none(self):
        from contract_agent.auth import _get_header_case_insensitive
        assert _get_header_case_insensitive(None, "Authorization") is None

    def test_non_dict_headers_returns_none(self):
        from contract_agent.auth import _get_header_case_insensitive
        assert _get_header_case_insensitive("not-a-dict", "Authorization") is None
        assert _get_header_case_insensitive(["list"], "Authorization") is None


class TestMaskTenantId:
    """Unit tests for _mask_tenant_id — operational privacy."""

    def test_full_tenant_id_masked(self):
        from contract_agent.auth import _mask_tenant_id
        assert _mask_tenant_id("tenant-synth-alpha") == "tena*** (18)"

    def test_short_tenant_id(self):
        from contract_agent.auth import _mask_tenant_id
        # Even short IDs only show first 4 chars max
        assert _mask_tenant_id("ab") == "ab*** (2)"

    def test_empty_string(self):
        from contract_agent.auth import _mask_tenant_id
        assert _mask_tenant_id("") == "<empty> (0)"

    def test_none(self):
        from contract_agent.auth import _mask_tenant_id
        assert _mask_tenant_id(None) == "<none>"

    def test_non_string(self):
        from contract_agent.auth import _mask_tenant_id
        assert _mask_tenant_id(123).startswith("<non-str:")
        assert _mask_tenant_id(["list"]).startswith("<non-str:")

    def test_full_tenant_id_not_in_output(self):
        """Mask must NEVER leak full tenant_id — operational privacy."""
        from contract_agent.auth import _mask_tenant_id
        full = "tenant-synth-alpha"
        masked = _mask_tenant_id(full)
        assert full not in masked
        # Only the first 4-char prefix is allowed
        assert "synth" not in masked
        assert "alpha" not in masked


class TestDec026StandaloneInvariant:
    """
    DEC-026: auth.py is a separate deployment unit; ZERO imports from
    contract_agent.* are allowed. Any import would couple the standalone
    authorizer's deployment to the main agent's Docker image.

    AST-based check (not source-text) — substring matching against source
    would false-positive on docstring mentions of the rule itself.
    """

    def test_auth_module_has_no_contract_agent_imports(self):
        import ast
        import inspect
        import contract_agent.auth as auth_mod

        source = inspect.getsource(auth_mod)
        tree = ast.parse(source)

        violations = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                # `from X import Y` — check module path
                module = node.module or ""
                if module == "contract_agent" or module.startswith("contract_agent."):
                    violations.append(f"from {module} import ...")
            elif isinstance(node, ast.Import):
                # `import X` — check each name
                for alias in node.names:
                    if alias.name == "contract_agent" or alias.name.startswith("contract_agent."):
                        violations.append(f"import {alias.name}")

        assert not violations, \
            f"DEC-026 violation: auth.py has forbidden contract_agent imports: {violations}"
