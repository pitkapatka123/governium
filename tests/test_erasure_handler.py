"""
Tests for erasure_handler in handler.py — GDPR Art.17 right to erasure.

Verifies RBAC enforcement, cross-store deletion, partial failure handling,
and audit trail creation.

Run from project root:
    python -m pytest tests/test_erasure_handler.py -v
"""

import json
import pytest
from unittest.mock import patch, MagicMock


# ---- Helpers ----

def _make_erasure_event(subject_id="subj-uuid-123", tenant_id="tenant_abc", role="admin"):
    """Build an API Gateway event for DELETE /gdpr/erase/{subject_id}."""
    return {
        "pathParameters": {"subject_id": subject_id},
        "requestContext": {
            "authorizer": {
                "tenant_id": tenant_id,
                "role": role,
            }
        },
    }


# =============================================================
# RBAC enforcement
# =============================================================


class TestErasureRBAC:
    """RBAC checks — only admin and tech_lead can erase."""

    @patch("fidic_agent.handler._get_chromadb_client")
    @patch("fidic_agent.handler.DynamoPiiStore")
    @patch("fidic_agent.handler.DynamoStore")
    @patch("fidic_agent.handler.boto3")
    def test_admin_allowed(self, mock_boto3, mock_dynamo_cls, mock_pii_cls, mock_chroma):
        """Admin role can perform erasure."""
        from fidic_agent.handler import erasure_handler

        mock_pii = MagicMock()
        mock_pii.table.query.return_value = {"Items": []}
        mock_pii.delete_by_subject_ids.return_value = 0
        mock_pii_cls.return_value = mock_pii
        mock_dynamo_cls.return_value = MagicMock()
        mock_chroma.return_value = MagicMock()

        event = _make_erasure_event(role="admin")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 200

    @patch("fidic_agent.handler._get_chromadb_client")
    @patch("fidic_agent.handler.DynamoPiiStore")
    @patch("fidic_agent.handler.DynamoStore")
    @patch("fidic_agent.handler.boto3")
    def test_tech_lead_allowed(self, mock_boto3, mock_dynamo_cls, mock_pii_cls, mock_chroma):
        """Tech lead role can perform erasure."""
        from fidic_agent.handler import erasure_handler

        mock_pii = MagicMock()
        mock_pii.table.query.return_value = {"Items": []}
        mock_pii.delete_by_subject_ids.return_value = 0
        mock_pii_cls.return_value = mock_pii
        mock_dynamo_cls.return_value = MagicMock()
        mock_chroma.return_value = MagicMock()

        event = _make_erasure_event(role="tech_lead")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 200

    def test_viewer_rejected(self):
        """Viewer role gets 403."""
        from fidic_agent.handler import erasure_handler

        event = _make_erasure_event(role="viewer")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 403
        assert "permissions" in json.loads(result["body"])["error"].lower()

    def test_engineer_rejected(self):
        """Engineer role gets 403."""
        from fidic_agent.handler import erasure_handler

        event = _make_erasure_event(role="engineer")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 403


# =============================================================
# Input validation
# =============================================================


class TestErasureValidation:
    """Input validation for subject_id and auth context."""

    def test_invalid_subject_id_returns_400(self):
        """Subject ID with path traversal characters is rejected."""
        from fidic_agent.handler import erasure_handler

        event = _make_erasure_event(subject_id="../traversal")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 400
        assert "subject_id" in json.loads(result["body"])["error"]

    def test_empty_subject_id_returns_400(self):
        from fidic_agent.handler import erasure_handler

        event = _make_erasure_event(subject_id="")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 400

    def test_missing_auth_returns_403(self):
        """Missing authorizer context returns 403."""
        from fidic_agent.handler import erasure_handler

        event = {"pathParameters": {"subject_id": "valid-id"}}
        result = erasure_handler(event, None)
        assert result["statusCode"] == 403

    def test_missing_path_params_returns_400(self):
        from fidic_agent.handler import erasure_handler

        event = {
            "pathParameters": {},
            "requestContext": {"authorizer": {"tenant_id": "t1", "role": "admin"}},
        }
        result = erasure_handler(event, None)
        assert result["statusCode"] == 400


# =============================================================
# Cross-store erasure
# =============================================================


class TestErasureCrossStore:
    """Tests for the cross-store deletion flow."""

    @patch("fidic_agent.handler._get_chromadb_client")
    @patch("fidic_agent.handler.DynamoPiiStore")
    @patch("fidic_agent.handler.DynamoStore")
    @patch("fidic_agent.handler.boto3")
    def test_happy_path_deletes_across_stores(self, mock_boto3, mock_dynamo_cls,
                                                mock_pii_cls, mock_get_chroma):
        """Successful erasure deletes PII, chunks, S3, and creates audit record."""
        from fidic_agent.handler import erasure_handler

        # Setup PII store mock
        mock_pii = MagicMock()
        mock_pii.table.query.return_value = {
            "Items": [{
                "PK": "TENANT#tenant_abc",
                "SK": "PII#contract.pdf",
                "source": "contract.pdf",
                "mappings": json.dumps([{"uuid": "subj-uuid-123", "label": "PERSON"}]),
            }]
        }
        mock_pii.delete_by_subject_ids.return_value = 1
        mock_pii_cls.return_value = mock_pii

        # Setup DynamoStore mock
        mock_dynamo = MagicMock()
        mock_dynamo_cls.return_value = mock_dynamo

        # Setup ChromaDB mock — one collection with matching chunk
        mock_collection = MagicMock()
        mock_collection.get.return_value = {
            "ids": ["chunk-1", "chunk-2"],
            "metadatas": [
                {"data_subject_ids": '["subj-uuid-123"]'},
                {"data_subject_ids": '["other-uuid"]'},
            ],
        }
        mock_chroma_client = MagicMock()
        mock_chroma_client.get_collection.return_value = mock_collection
        mock_get_chroma.return_value = mock_chroma_client

        # Setup S3 mock
        mock_s3 = MagicMock()
        mock_boto3.client.return_value = mock_s3

        event = _make_erasure_event()
        result = erasure_handler(event, None)

        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["erased"] is True
        assert body["mappings_deleted"] == 1
        assert body["chunks_deleted"] >= 1
        assert "contract.pdf" in body["files_affected"]

        # Verify audit was created
        mock_dynamo.append_audit.assert_called_once()
        audit_args = mock_dynamo.append_audit.call_args
        assert audit_args[0][0] == "tenant_abc"
        assert audit_args[0][2]["action"] == "gdpr_erasure"

    @patch("fidic_agent.handler._get_chromadb_client")
    @patch("fidic_agent.handler.DynamoPiiStore")
    @patch("fidic_agent.handler.DynamoStore")
    @patch("fidic_agent.handler.boto3")
    def test_partial_failure_returns_200_with_errors(self, mock_boto3, mock_dynamo_cls,
                                                      mock_pii_cls, mock_get_chroma):
        """If S3 fails but PII succeeds, return 200 with errors list."""
        from fidic_agent.handler import erasure_handler

        mock_pii = MagicMock()
        mock_pii.table.query.return_value = {
            "Items": [{
                "PK": "TENANT#t1", "SK": "PII#f.pdf",
                "source": "f.pdf",
                "mappings": json.dumps([{"uuid": "subj-uuid-123", "label": "PERSON"}]),
            }]
        }
        mock_pii.delete_by_subject_ids.return_value = 1
        mock_pii_cls.return_value = mock_pii

        mock_dynamo_cls.return_value = MagicMock()

        # ChromaDB works
        mock_chroma_client = MagicMock()
        mock_collection = MagicMock()
        mock_collection.get.return_value = {"ids": [], "metadatas": []}
        mock_chroma_client.get_collection.return_value = mock_collection
        mock_get_chroma.return_value = mock_chroma_client

        # S3 fails
        mock_s3 = MagicMock()
        mock_s3.delete_object.side_effect = Exception("S3 access denied")
        mock_boto3.client.return_value = mock_s3

        event = _make_erasure_event()
        result = erasure_handler(event, None)

        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["erased"] is True
        assert body["mappings_deleted"] == 1
        assert len(body["errors"]) > 0

    @patch("fidic_agent.handler._get_chromadb_client")
    @patch("fidic_agent.handler.DynamoPiiStore")
    @patch("fidic_agent.handler.DynamoStore")
    @patch("fidic_agent.handler.boto3")
    def test_all_steps_fail_returns_500(self, mock_boto3, mock_dynamo_cls,
                                         mock_pii_cls, mock_get_chroma):
        """If all deletion steps fail and nothing was deleted, return 500."""
        from fidic_agent.handler import erasure_handler

        mock_pii = MagicMock()
        mock_pii.table.query.side_effect = Exception("DynamoDB error")
        mock_pii.delete_by_subject_ids.side_effect = Exception("DynamoDB error")
        mock_pii_cls.return_value = mock_pii

        mock_dynamo_cls.return_value = MagicMock()
        mock_get_chroma.side_effect = Exception("EFS unavailable")
        mock_boto3.client.side_effect = Exception("S3 unavailable")

        event = _make_erasure_event()
        result = erasure_handler(event, None)

        assert result["statusCode"] == 500
        body = json.loads(result["body"])
        assert body["erased"] is False
        assert len(body["errors"]) > 0
