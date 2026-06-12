"""
Lambda Authorizer — Cognito JWT validation for API Gateway.

Validates RS256-signed JWTs from Cognito User Pool.
Extracts tenant_id (custom claim) and role (cognito:groups).
Returns IAM policy document with context for downstream Lambdas.

Deployment: zip package (NOT container). No VPC. 256MB / 10s.
Handler string for Terraform: contract_agent.auth.handler

Ref: Whitepaper Section 4.3, Phase 2 Lambda #4.
"""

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
    Lambda Authorizer entry point.

    Event structure (API Gateway TOKEN authorizer):
        event["authorizationToken"] = "Bearer eyJ..."
        event["methodArn"] = "arn:aws:execute-api:..."

    Returns IAM policy document with context (tenant_id, role) on success.
    Returns "Unauthorized" string on any validation failure (API Gateway 401).

    Fail closed (ADR #9): any error = deny. Never substitute, never degrade.
    """
    try:
        # ---- Extract token ----
        token_str = event.get("authorizationToken", "")
        if not token_str.startswith("Bearer "):
            logger.warning("Missing or malformed Bearer token")
            raise ValueError("No Bearer token")

        token = token_str[7:]  # Strip "Bearer " prefix
        method_arn = event.get("methodArn", "")

        # ---- Validate JWT ----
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
        if not tenant_id or not _SAFE_TENANT_RE.match(tenant_id):
            logger.warning("Missing or invalid tenant_id in JWT: %r", tenant_id[:64] if tenant_id else "")
            return _build_policy(
                principal_id=claims.get("sub", "unknown"),
                effect="Deny",
                resource_arn=method_arn,
            )

        # ---- Extract role ----
        groups = claims.get("cognito:groups", [])
        role = _resolve_role(groups)

        # ---- Build Allow policy ----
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
