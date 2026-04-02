"""
Tests for fidic_agent/handler.py — Lambda entry point wiring.

Run from project root:
    python -m pytest tests/test_handler.py -v

What these tests verify:
    - Local mode uses LocalStore (no DynamoDB dependency)
    - Lambda mode uses DynamoStore via get_store()
    - Lambda mode extracts tenant_id from event.requestContext.authorizer
    - Lambda mode IGNORES tenant_id from request body (security invariant)
    - Handler returns well-formed response with statusCode and body

These tests verify WIRING, not DynamoDB behavior. All store and agent
calls are mocked.
"""

import json
import pytest
from unittest.mock import patch, MagicMock


def _make_event(message="hello", session_id="sess-1", tenant_id="tenant-abc"):
    """Build a Lambda event with body and requestContext."""
    return {
        "body": json.dumps({"message": message, "session_id": session_id}),
        "requestContext": {
            "authorizer": {
                "tenant_id": tenant_id,
            }
        },
    }


# =============================================================
# Local mode
# =============================================================

class TestHandlerLocalMode:
    """Tests for handler behavior in RUNTIME=local."""

    @patch("fidic_agent.handler.handle_message", return_value=("response", []))
    @patch("fidic_agent.handler.get_store")
    @patch("fidic_agent.handler.RUNTIME", "local")
    def test_local_mode_calls_store_without_tenant_id(self, mock_get_store, mock_handle):
        """In local mode, store methods are called without tenant_id.
        Contract: LocalStore's interface takes (session_id) not
        (tenant_id, session_id). Local dev is single-tenant."""
        mock_store = MagicMock()
        mock_store.load_session.return_value = []
        mock_get_store.return_value = mock_store

        from fidic_agent.handler import lambda_handler
        event = {"body": json.dumps({"message": "test", "session_id": "s1"})}
        result = lambda_handler(event, None)

        assert result["statusCode"] == 200
        mock_store.load_session.assert_called_once_with("s1")
        mock_store.save_session.assert_called_once()
        # First arg should be session_id, not tenant_id
        assert mock_store.save_session.call_args[0][0] == "s1"

    @patch("fidic_agent.handler.handle_message", return_value=("response", []))
    @patch("fidic_agent.handler.get_store")
    @patch("fidic_agent.handler.RUNTIME", "local")
    def test_local_mode_returns_decorated_response(self, mock_get_store, mock_handle):
        """Handler must return statusCode 200 and JSON body with ai_disclosure.
        Contract: every response carries Art.50 compliance metadata."""
        mock_store = MagicMock()
        mock_store.load_session.return_value = []
        mock_get_store.return_value = mock_store

        from fidic_agent.handler import lambda_handler
        event = {"body": json.dumps({"message": "test", "session_id": "s1"})}
        result = lambda_handler(event, None)

        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert "ai_disclosure" in body
        assert "content" in body


# =============================================================
# Lambda mode
# =============================================================

class TestHandlerLambdaMode:
    """Tests for handler behavior in RUNTIME=lambda."""

    @patch("fidic_agent.handler.handle_message", return_value=("response", []))
    @patch("fidic_agent.handler.get_store")
    @patch("fidic_agent.handler.RUNTIME", "lambda")
    def test_lambda_mode_extracts_tenant_id_from_authorizer(self, mock_get_store, mock_handle):
        """In lambda mode, tenant_id comes from event.requestContext.authorizer.
        Contract: tenant_id is set by the Lambda Authorizer after JWT validation.
        This is the ONLY trusted source for tenant identity."""
        mock_store = MagicMock()
        mock_store.load_session.return_value = []
        mock_get_store.return_value = mock_store

        from fidic_agent.handler import lambda_handler
        event = _make_event(tenant_id="tenant-xyz")
        lambda_handler(event, None)

        mock_store.load_session.assert_called_once_with("tenant-xyz", "sess-1")

    @patch("fidic_agent.handler.handle_message", return_value=("response", []))
    @patch("fidic_agent.handler.get_store")
    @patch("fidic_agent.handler.RUNTIME", "lambda")
    def test_lambda_mode_passes_tenant_id_to_save(self, mock_get_store, mock_handle):
        """save_session must receive tenant_id as first argument in lambda mode.
        Contract: DynamoStore.save_session(tenant_id, session_id, messages)
        uses tenant_id to construct PK=TENANT#{tenant_id}."""
        mock_store = MagicMock()
        mock_store.load_session.return_value = []
        mock_get_store.return_value = mock_store

        from fidic_agent.handler import lambda_handler
        event = _make_event(tenant_id="tenant-save")
        lambda_handler(event, None)

        mock_store.save_session.assert_called_once()
        assert mock_store.save_session.call_args[0][0] == "tenant-save"
        assert mock_store.save_session.call_args[0][1] == "sess-1"

    @patch("fidic_agent.handler.handle_message", return_value=("response", []))
    @patch("fidic_agent.handler.get_store")
    @patch("fidic_agent.handler.RUNTIME", "lambda")
    def test_lambda_mode_passes_tenant_id_to_audit(self, mock_get_store, mock_handle):
        """append_audit must receive tenant_id as first argument in lambda mode.
        Contract: audit records are scoped by tenant via PK=TENANT#{tenant_id}."""
        mock_store = MagicMock()
        mock_store.load_session.return_value = []
        mock_get_store.return_value = mock_store

        from fidic_agent.handler import lambda_handler
        event = _make_event(tenant_id="tenant-audit")
        lambda_handler(event, None)

        mock_store.append_audit.assert_called_once()
        assert mock_store.append_audit.call_args[0][0] == "tenant-audit"
        assert mock_store.append_audit.call_args[0][1] == "sess-1"


# =============================================================
# Security: tenant_id from body must be ignored
# =============================================================

class TestTenantIdSecurity:
    """Tests for the security invariant: tenant_id from body is never used."""

    @patch("fidic_agent.handler.handle_message", return_value=("response", []))
    @patch("fidic_agent.handler.get_store")
    @patch("fidic_agent.handler.RUNTIME", "lambda")
    def test_tenant_id_from_body_is_ignored(self, mock_get_store, mock_handle):
        """If request body contains tenant_id, it must be ignored.
        Contract: accepting tenant_id from the body would allow any
        authenticated user to impersonate another tenant — a complete
        tenant isolation bypass. Only the Authorizer's tenant_id is trusted."""
        mock_store = MagicMock()
        mock_store.load_session.return_value = []
        mock_get_store.return_value = mock_store

        from fidic_agent.handler import lambda_handler
        event = {
            "body": json.dumps({
                "message": "test",
                "session_id": "s1",
                "tenant_id": "evil-tenant",  # MUST be ignored
            }),
            "requestContext": {
                "authorizer": {
                    "tenant_id": "real-tenant",
                }
            },
        }
        lambda_handler(event, None)

        # All store calls must use "real-tenant", never "evil-tenant"
        mock_store.load_session.assert_called_once_with("real-tenant", "s1")
        assert mock_store.save_session.call_args[0][0] == "real-tenant"
        assert mock_store.append_audit.call_args[0][0] == "real-tenant"
