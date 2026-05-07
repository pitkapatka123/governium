"""
Lambda Authorizer — Cognito JWT validation for API Gateway (REQUEST type).

Validates RS256-signed JWTs from Cognito User Pool.
Extracts tenant_id (custom claim) and role (cognito:groups).
Compares JWT custom:tenant_id against stageVariables.expected_tenant_id
(cross-tenant spoof gate; Sprint 1 phase-boundary game-day finding S01).
Returns IAM policy document with context for downstream Lambdas.

Deployment: zip package (NOT container). No VPC. 256MB / 10s.
Handler string for Terraform: contract_agent.auth.handler

Authorizer type: REQUEST (was TOKEN pre-S01). API Gateway sends:
    event["headers"]["Authorization"] = "Bearer eyJ..."
    event["stageVariables"]["expected_tenant_id"] = "tenant-..."
    event["methodArn"] = "arn:aws:execute-api:..."

Ref: Whitepaper Section 4.3, Phase 2 Lambda #4.
DEC-026: Standalone — zero `from contract_agent` imports.
"""

import hmac
import os
import re
import json
import logging
import threading
import urllib.request

import jwt  # PyJWT

logger = logging.getLogger(__name__)

# ---- Environment variables (set by Terraform, NOT from contract_agent.config) ----
# This module is a separate deployment unit. It must work standalone.
_COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID", "")
_COGNITO_CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID", "")
_AWS_REGION = os.environ.get("AWS_REGION", "eu-central-1")

if not _COGNITO_USER_POOL_ID or not _COGNITO_CLIENT_ID:
    # Log but don't crash at import time — allows test imports without env vars.
    # handler() will fail closed if these are empty at runtime.
    logger.warning("COGNITO_USER_POOL_ID or COGNITO_CLIENT_ID not set in environment")

_COGNITO_ISSUER = f"https://cognito-idp.{_AWS_REGION}.amazonaws.com/{_COGNITO_USER_POOL_ID}"
_JWKS_URL = f"{_COGNITO_ISSUER}/.well-known/jwks.json"

# ---- Input validation (same pattern as handler.py C-01) ----
_SAFE_TENANT_RE = re.compile(r'^[a-zA-Z0-9_\-]{1,64}$')

# ---- Role priority (whitepaper Section 4.3, ADR #13) ----
# First match wins. admin is highest priority, viewer is default.
ROLE_PRIORITY = [
    "admin", "tech_lead", "safety_officer", "pm", "contract_manager",
    "technical_manager", "engineer", "site_manager",
    "commissioning_manager", "designer", "viewer",
]
_ROLE_SET = frozenset(ROLE_PRIORITY)

# ---- JWKS cache (cold-start pattern, matches config.py API key caching) ----
_jwks_client = None
_jwks_lock = threading.Lock()


_JWKS_CACHE_TTL = 3600  # C-03: refresh JWKS every hour to prevent cache poisoning


def _get_jwks_client():
    """Return cached PyJWT JWKClient. Thread-safe, fetches JWKS on first call.
    C-03: Uses lifespan parameter so JWKS keys are re-fetched after TTL."""
    global _jwks_client
    if _jwks_client is not None:
        return _jwks_client
    with _jwks_lock:
        if _jwks_client is not None:
            return _jwks_client
        _jwks_client = jwt.PyJWKClient(_JWKS_URL, lifespan=_JWKS_CACHE_TTL)
        return _jwks_client


def _resolve_role(groups):
    """
    Map Cognito groups to the highest-priority role.

    groups: list of Cognito group names from cognito:groups claim.
    Returns the highest-priority role found, or "viewer" as default.
    """
    # C-04: Validate groups is actually a list, not a string or other type.
    # A string like "admin" would iterate as {'a','d','m','i','n'} — wrong.
    if not groups or not isinstance(groups, list):
        return "viewer"
    group_set = set(groups)
    for role in ROLE_PRIORITY:
        if role in group_set:
            return role
    return "viewer"


def _wildcard_resource(method_arn):
    """
    Replace method+path in API Gateway ARN with wildcard.

    Input:  arn:aws:execute-api:eu-central-1:123:abc/prod/GET/chat
    Output: arn:aws:execute-api:eu-central-1:123:abc/prod/*

    API Gateway caches authorizer responses per token. Wildcarding ensures
    one auth result covers all routes for the same token.
    """
    # ARN format: arn:aws:execute-api:region:account:api-id/stage/method/resource
    # Split on "/" and keep everything up to and including stage
    parts = method_arn.split("/")
    # parts[0] = "arn:aws:execute-api:region:account:api-id"
    # parts[1] = "stage"
    # parts[2+] = "method/resource/..."
    if len(parts) >= 2:
        return parts[0] + "/" + parts[1] + "/*"
    # L-04: Log malformed ARN loudly instead of silently returning
    logger.error("Malformed method ARN (no stage separator): %s", method_arn)
    return method_arn


def _get_header_case_insensitive(headers, name):
    """
    Case-insensitive header lookup.

    HTTP header names are case-insensitive per RFC 7230. API Gateway may pass
    headers in any case ("Authorization", "authorization", "AUTHORIZATION");
    behavior depends on client + API Gateway configuration. Look up by lower-cased
    comparison so we don't miss a valid header.

    Returns the header value or None if not found / headers is not a dict.
    """
    if not isinstance(headers, dict):
        return None
    target = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target:
            return value
    return None


def _mask_tenant_id(tenant_id):
    """
    Mask a tenant_id for log output. Operational privacy — do NOT log full values.

    Returns "<first4>*** (<length>)" or "<empty> (0)" or "<invalid> (<type>)".
    """
    if tenant_id is None:
        return "<none>"
    if not isinstance(tenant_id, str):
        return f"<non-str:{type(tenant_id).__name__}>"
    if not tenant_id:
        return "<empty> (0)"
    prefix = tenant_id[:4]
    return f"{prefix}*** ({len(tenant_id)})"


def _log_authz_deny(reason, jwt_tenant_id="", stage_tenant_id=""):
    """
    Emit a structured authz_deny log line. Tenant IDs are masked.

    Single source for the deny-log shape so the format stays consistent across
    every reject path (cross-tenant spoof, missing header, missing stage var,
    JWT validation failure).
    """
    logger.warning(
        json.dumps({
            "event": "authz_deny",
            "reason": reason,
            "jwt_tenant_id": _mask_tenant_id(jwt_tenant_id),
            "stage_tenant_id": _mask_tenant_id(stage_tenant_id),
        })
    )


def _build_policy(principal_id, effect, resource_arn, context=None):
    """Build IAM policy document for API Gateway."""
    policy = {
        "principalId": principal_id,
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [{
                "Action": "execute-api:Invoke",
                "Effect": effect,
                "Resource": _wildcard_resource(resource_arn),
            }],
        },
    }
    if context:
        # API Gateway context values must be strings, numbers, or booleans
        policy["context"] = {k: str(v) if not isinstance(v, (int, float, bool)) else v
                            for k, v in context.items()}
    return policy


def handler(event, context):
    """
    Lambda Authorizer entry point (REQUEST type — S01 phase-boundary fix).

    Event structure (API Gateway REQUEST authorizer):
        event["headers"]["Authorization"] = "Bearer eyJ..."  (case-insensitive)
        event["stageVariables"]["expected_tenant_id"] = "tenant-..."
        event["methodArn"] = "arn:aws:execute-api:..."

    Authorization gates (all must pass):
      1. Authorization header present and Bearer-prefixed.
      2. JWT signature + issuer + audience + exp valid (existing crypto path).
      3. token_use == "id" (only ID tokens carry custom:tenant_id).
      4. custom:tenant_id present + matches _SAFE_TENANT_RE.
      5. stageVariables.expected_tenant_id present + non-empty.
      6. JWT custom:tenant_id == stageVariables.expected_tenant_id (S01 spoof gate).

    Returns IAM policy document with context (tenant_id, role) on success.
    Returns "Unauthorized" string on any validation failure (API Gateway 401).

    Fail closed (ADR #9): any error = deny. Never substitute, never degrade.

    The cross-tenant comparison uses hmac.compare_digest (timing-safe) even
    though tenant_ids are not secrets; defense-in-depth against any hypothetical
    side-channel signal during cross-tenant probing.
    """
    method_arn = event.get("methodArn", "") if isinstance(event, dict) else ""
    try:
        # ---- Extract Authorization header (case-insensitive) ----
        headers = event.get("headers") if isinstance(event, dict) else None
        auth_value = _get_header_case_insensitive(headers, "Authorization")
        if not isinstance(auth_value, str) or not auth_value.startswith("Bearer "):
            _log_authz_deny("missing_authorization")
            return "Unauthorized"

        token = auth_value[7:]  # Strip "Bearer " prefix

        # ---- Extract expected_tenant_id from stage variables ----
        # Read stage var BEFORE JWT crypto so we don't burn JWKS cycles when
        # the request shape is malformed. Crypto path is unchanged below.
        stage_vars = event.get("stageVariables") if isinstance(event, dict) else None
        if not isinstance(stage_vars, dict):
            _log_authz_deny("missing_stage_var")
            return "Unauthorized"
        expected_tenant_id = stage_vars.get("expected_tenant_id", "")
        if not isinstance(expected_tenant_id, str) or not expected_tenant_id:
            _log_authz_deny("missing_stage_var", stage_tenant_id=expected_tenant_id or "")
            return "Unauthorized"

        # ---- Validate JWT (load-bearing crypto path — DO NOT TOUCH) ----
        jwks_client = _get_jwks_client()
        signing_key = jwks_client.get_signing_key_from_jwt(token)

        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience=_COGNITO_CLIENT_ID,
            issuer=_COGNITO_ISSUER,
            options={"require": ["exp", "iss", "sub", "aud"]},  # M-04: require aud
        )

        # ---- Verify token type ----
        # Only ID tokens carry custom claims (custom:tenant_id).
        # Access tokens have token_use="access" and lack custom attributes.
        token_use = claims.get("token_use", "")
        if token_use != "id":
            logger.warning("Rejected non-ID token (token_use=%s)", token_use)
            raise ValueError("Not an ID token")

        # ---- Extract tenant_id ----
        tenant_id = claims.get("custom:tenant_id", "")
        if not tenant_id or not isinstance(tenant_id, str) or not _SAFE_TENANT_RE.match(tenant_id):
            logger.warning("Missing or invalid tenant_id in JWT: %r",
                           tenant_id[:64] if isinstance(tenant_id, str) else "<non-str>")
            raise ValueError("Invalid tenant_id")

        # ---- Cross-tenant spoof gate (S01 — Sprint 1 phase-boundary game day) ----
        # Compare JWT-asserted tenant_id against the API Gateway stage's
        # expected_tenant_id (configured per-stage via stageVariables).
        # Mismatch = JWT is from a different tenant than the stage allows = spoof.
        # Use compare_digest for timing-safe equality (defense-in-depth even
        # though tenant_ids aren't secrets — eliminates side-channel signal).
        # Encode to bytes; both values are validated as non-empty strings above.
        if not hmac.compare_digest(
            tenant_id.encode("utf-8"),
            expected_tenant_id.encode("utf-8"),
        ):
            _log_authz_deny(
                "cross_tenant_spoof_detected",
                jwt_tenant_id=tenant_id,
                stage_tenant_id=expected_tenant_id,
            )
            return "Unauthorized"

        # ---- Extract role ----
        groups = claims.get("cognito:groups", [])
        role = _resolve_role(groups)

        # ---- Build Allow policy ----
        # Note: tenant_id flowed into Lambda context is the JWT-asserted value
        # (not the stage var). The cross-tenant gate above guarantees they match,
        # but downstream Lambdas continue to read the JWT-derived value per
        # existing contract (DEC-024 PII adapter, dynamo_store tenant scoping).
        principal_id = claims.get("sub", "unknown")
        return _build_policy(
            principal_id=principal_id,
            effect="Allow",
            resource_arn=method_arn,
            context={
                "tenant_id": tenant_id,
                "role": role,
                "sub": principal_id,
            },
        )

    except jwt.InvalidTokenError as e:
        # R3-02: Catch parent class. ExpiredSignatureError is a subclass —
        # check type for specific logging, single except block for correctness.
        if isinstance(e, jwt.ExpiredSignatureError):
            logger.warning("JWT expired")
        else:
            logger.warning("JWT validation failed: %s", e)
        return "Unauthorized"
    except Exception as e:
        # Fail closed — never return a policy on unexpected errors
        logger.error("Authorizer error: %s", e, exc_info=True)
        return "Unauthorized"
