"""
Tests for erasure_handler in handler.py — GDPR Art.17 right to erasure.

Verifies RBAC enforcement, cross-store deletion, partial failure handling,
audit trail creation, and HMAC tamper-evidence on audit records.

Run from project root:
    python -m pytest tests/test_erasure_handler.py -v
"""

import json
import secrets
import pytest
from unittest.mock import patch, MagicMock, ANY

import contract_agent.config as _cfg


# ---- HMAC key fixture ----
# erasure_handler -> _hmac_content -> get_audit_hmac_key().
# Without a key, every erasure test that reaches Step E would fail trying
# to read AUDIT_HMAC_KEY from the environment. Install a known test key
# for the duration of every test in this module (same pattern as test_handler.py).
_TEST_HMAC_KEY = secrets.token_bytes(32)


@pytest.fixture(autouse=True)
def _install_test_hmac_key(monkeypatch):
    monkeypatch.setattr(_cfg, "_cached_audit_hmac_key", None)
    monkeypatch.setattr(_cfg, "get_audit_hmac_key", lambda: _TEST_HMAC_KEY)
    yield
    monkeypatch.setattr(_cfg, "_cached_audit_hmac_key", None)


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

    @patch("contract_agent.handler._get_chromadb_client")
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_admin_allowed(self, mock_s3, mock_get_dynamo_store, mock_pii_cls, mock_chroma):
        """Admin role can perform erasure."""
        from contract_agent.handler import erasure_handler

        mock_pii = MagicMock()
        mock_pii.table.query.return_value = {"Items": []}
        mock_pii.delete_by_subject_ids.return_value = 0
        mock_pii_cls.return_value = mock_pii
        mock_dynamo = MagicMock()
        # P1-10: configure query explicitly so the external sweep
        # sees a valid empty page instead of a MagicMock stub.
        mock_dynamo.table.query.return_value = {
            "Items": [], "LastEvaluatedKey": None,
        }
        mock_get_dynamo_store.return_value = mock_dynamo
        mock_chroma.return_value = MagicMock()

        event = _make_erasure_event(role="admin")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 200

    @patch("contract_agent.handler._get_chromadb_client")
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_tech_lead_allowed(self, mock_s3, mock_get_dynamo_store, mock_pii_cls, mock_chroma):
        """Tech lead role can perform erasure."""
        from contract_agent.handler import erasure_handler

        mock_pii = MagicMock()
        mock_pii.table.query.return_value = {"Items": []}
        mock_pii.delete_by_subject_ids.return_value = 0
        mock_pii_cls.return_value = mock_pii
        mock_dynamo = MagicMock()
        # P1-10: configure query explicitly so the external sweep
        # sees a valid empty page instead of a MagicMock stub.
        mock_dynamo.table.query.return_value = {
            "Items": [], "LastEvaluatedKey": None,
        }
        mock_get_dynamo_store.return_value = mock_dynamo
        mock_chroma.return_value = MagicMock()

        event = _make_erasure_event(role="tech_lead")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 200

    def test_viewer_rejected(self):
        """Viewer role gets 403."""
        from contract_agent.handler import erasure_handler

        event = _make_erasure_event(role="viewer")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 403
        assert "permissions" in json.loads(result["body"])["error"].lower()

    def test_engineer_rejected(self):
        """Engineer role gets 403."""
        from contract_agent.handler import erasure_handler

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
        from contract_agent.handler import erasure_handler

        event = _make_erasure_event(subject_id="../traversal")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 400
        assert "subject_id" in json.loads(result["body"])["error"]

    def test_empty_subject_id_returns_400(self):
        from contract_agent.handler import erasure_handler

        event = _make_erasure_event(subject_id="")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 400

    def test_missing_auth_returns_403(self):
        """Missing authorizer context returns 403."""
        from contract_agent.handler import erasure_handler

        event = {"pathParameters": {"subject_id": "valid-id"}}
        result = erasure_handler(event, None)
        assert result["statusCode"] == 403

    def test_missing_path_params_returns_400(self):
        from contract_agent.handler import erasure_handler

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

    @patch("contract_agent.handler._get_chromadb_client")
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_happy_path_deletes_across_stores(self, mock_s3, mock_get_dynamo_store,
                                                mock_pii_cls, mock_get_chroma):
        """Successful erasure deletes PII, chunks, S3, and creates audit record."""
        from contract_agent.handler import erasure_handler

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
        # P1-10: configure .table.query so the external sweep
        # sees an empty page.
        mock_dynamo.table.query.return_value = {
            "Items": [], "LastEvaluatedKey": None,
        }
        mock_get_dynamo_store.return_value = mock_dynamo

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

    @patch("contract_agent.handler._get_chromadb_client")
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_partial_failure_returns_200_with_errors(self, mock_s3, mock_get_dynamo_store,
                                                      mock_pii_cls, mock_get_chroma):
        """If S3 fails but PII succeeds, return 200 with errors list."""
        from contract_agent.handler import erasure_handler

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

        mock_dynamo = MagicMock()
        # P1-10: configure .table.query explicitly.
        mock_dynamo.table.query.return_value = {
            "Items": [], "LastEvaluatedKey": None,
        }
        mock_get_dynamo_store.return_value = mock_dynamo

        # ChromaDB works
        mock_chroma_client = MagicMock()
        mock_collection = MagicMock()
        mock_collection.get.return_value = {"ids": [], "metadatas": []}
        mock_chroma_client.get_collection.return_value = mock_collection
        mock_get_chroma.return_value = mock_chroma_client

        # S3 fails
        mock_s3.delete_object.side_effect = Exception("S3 access denied")

        event = _make_erasure_event()
        result = erasure_handler(event, None)

        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["erased"] is True
        assert body["mappings_deleted"] == 1
        assert len(body["errors"]) > 0

    @patch("contract_agent.handler._get_chromadb_client")
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_all_steps_fail_returns_500(self, mock_s3, mock_get_dynamo_store,
                                         mock_pii_cls, mock_get_chroma):
        """If all deletion steps fail and nothing was deleted, return 500."""
        from contract_agent.handler import erasure_handler

        mock_pii = MagicMock()
        mock_pii.table.query.side_effect = Exception("DynamoDB error")
        mock_pii.delete_by_subject_ids.side_effect = Exception("DynamoDB error")
        mock_pii_cls.return_value = mock_pii

        mock_dynamo = MagicMock()
        # Configure query to return an empty page so the defensive
        # guards in _erasure_delete_external_artifacts don't log
        # false-positive shape-drift warnings.
        mock_dynamo.table.query.return_value = {
            "Items": [], "LastEvaluatedKey": None,
        }
        mock_get_dynamo_store.return_value = mock_dynamo
        mock_get_chroma.side_effect = Exception("EFS unavailable")
        mock_s3.delete_object.side_effect = Exception("S3 unavailable")

        event = _make_erasure_event()
        result = erasure_handler(event, None)

        assert result["statusCode"] == 500
        body = json.loads(result["body"])
        assert body["erased"] is False
        assert len(body["errors"]) > 0


# =============================================================
# P1-10 — external artifact sweep (EXTCACHE# + EXTBUDGET#)
# =============================================================


class TestErasureExternalArtifacts:
    """P1-10 audit fix — GDPR Art.17 completeness requires that
    EXTCACHE# and EXTBUDGET# items for a tenant are swept during
    erasure. The cache entries contain NORMALIZED English queries
    that may still reflect PII from the original Bulgarian question
    (even after router scrubbing, pseudonym UUIDs can be derived
    from the original entity).

    Uses moto directly to create real EXTCACHE/EXTBUDGET items
    and verify the sweep path actually deletes them."""

    def test_external_sweep_deletes_extcache_and_extbudget(self):
        """Seed a tenant partition with EXTCACHE# and EXTBUDGET#
        items via the real store classes, run the erasure handler,
        and verify every item is gone."""
        import secrets
        import boto3
        from moto import mock_aws

        with mock_aws():
            resource = boto3.resource(
                "dynamodb", region_name="eu-central-1"
            )
            TABLE_NAME = "governium-test-tenant-data"
            resource.create_table(
                TableName=TABLE_NAME,
                KeySchema=[
                    {"AttributeName": "PK", "KeyType": "HASH"},
                    {"AttributeName": "SK", "KeyType": "RANGE"},
                ],
                AttributeDefinitions=[
                    {"AttributeName": "PK", "AttributeType": "S"},
                    {"AttributeName": "SK", "AttributeType": "S"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
            table = resource.Table(TABLE_NAME)

            # Seed 3 EXTCACHE# items and 1 EXTBUDGET# item under
            # PK=TENANT#tenant_abc (the tenant the erasure handler
            # will target).
            for i in range(3):
                table.put_item(Item={
                    "PK": "TENANT#tenant_abc",
                    "SK": f"EXTCACHE#hash{i}",
                    "results": "[]",
                    "content_hmac": "stub",
                    "hmac_key_version": "v1",
                    "ttl": 999999999,
                })
            table.put_item(Item={
                "PK": "TENANT#tenant_abc",
                "SK": "EXTBUDGET#2026-04",
                "count": 42,
            })
            # Seed an item under a DIFFERENT tenant that MUST survive.
            table.put_item(Item={
                "PK": "TENANT#other_tenant",
                "SK": "EXTCACHE#leave_me_alone",
                "results": "[]",
                "content_hmac": "stub",
                "hmac_key_version": "v1",
                "ttl": 999999999,
            })

            # Build a real DynamoStore bound to the moto resource
            # and substitute it via a factory patch.
            from contract_agent.state.dynamo_store import DynamoStore
            from contract_agent.handler import erasure_handler

            real_store = DynamoStore(
                TABLE_NAME, dynamodb_resource=resource,
            )
            # Skip the actual audit write (append_audit) since we
            # don't have HMAC keys configured in this test — the
            # erasure flow swallows audit failures.
            original_append = real_store.append_audit
            real_store.append_audit = MagicMock(return_value=None)

            def _factory(table_name=None):
                return real_store

            with patch(
                "contract_agent.handler.DYNAMODB_TABLE", TABLE_NAME,
            ), patch(
                "contract_agent.handler.get_dynamo_store",
                side_effect=_factory,
            ), patch(
                "contract_agent.handler._get_chromadb_client",
                return_value=MagicMock(
                    get_collection=MagicMock(
                        side_effect=Exception("no collection"),
                    ),
                ),
            ), patch(
                "contract_agent.handler._s3_client",
            ), patch(
                "contract_agent.handler.get_pii_store",
            ) as mock_get_pii:
                mock_pii = MagicMock()
                mock_pii.table.query.return_value = {"Items": []}
                mock_pii.delete_by_subject_ids.return_value = 0
                mock_get_pii.return_value = mock_pii

                event = _make_erasure_event(
                    tenant_id="tenant_abc", role="admin",
                )
                result = erasure_handler(event, None)

            # Erasure succeeded.
            assert result["statusCode"] == 200
            body = json.loads(result["body"])
            # All 4 target items should have been swept
            # (3 EXTCACHE# + 1 EXTBUDGET#).
            assert body["external_deleted"] == 4, (
                f"Expected 4 external items swept, got "
                f"{body['external_deleted']}. Body: {body}"
            )

            # Verify via direct DDB read: no EXTCACHE# or EXTBUDGET#
            # items remain for tenant_abc.
            from boto3.dynamodb.conditions import Key
            remaining = table.query(
                KeyConditionExpression=(
                    Key("PK").eq("TENANT#tenant_abc")
                    & Key("SK").begins_with("EXTCACHE#")
                ),
            )["Items"]
            assert remaining == []

            remaining_budget = table.query(
                KeyConditionExpression=(
                    Key("PK").eq("TENANT#tenant_abc")
                    & Key("SK").begins_with("EXTBUDGET#")
                ),
            )["Items"]
            assert remaining_budget == []

            # Other tenant's item must survive (tenant isolation).
            other = table.query(
                KeyConditionExpression=(
                    Key("PK").eq("TENANT#other_tenant")
                    & Key("SK").begins_with("EXTCACHE#")
                ),
            )["Items"]
            assert len(other) == 1


# =============================================================
# HMAC tamper-evidence on erasure audit records
# =============================================================


class TestErasureAuditHMAC:
    """Erasure audit records must carry content_hmac + hmac_key_version
    matching the tamper-evidence pattern in compliance.build_audit_record
    and compliance.build_external_search_audit_record. Without HMAC, a
    tamperer with DynamoDB write access could forge a fake 'we deleted
    the data' record."""

    @patch("contract_agent.handler._get_chromadb_client")
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_erasure_audit_record_has_hmac(self, mock_s3, mock_get_dynamo_store,
                                           mock_pii_cls, mock_chroma):
        """Erasure audit records must have HMAC tamper-evidence
        matching the pattern in compliance.build_audit_record."""
        from contract_agent.handler import erasure_handler

        mock_pii = MagicMock()
        mock_pii.table.query.return_value = {"Items": []}
        mock_pii.delete_by_subject_ids.return_value = 0
        mock_pii_cls.return_value = mock_pii

        mock_dynamo = MagicMock()
        mock_dynamo.table.query.return_value = {
            "Items": [], "LastEvaluatedKey": None,
        }
        mock_get_dynamo_store.return_value = mock_dynamo
        mock_chroma.return_value = MagicMock()

        event = _make_erasure_event(role="admin")
        result = erasure_handler(event, None)
        assert result["statusCode"] == 200

        # Extract the audit record from the DynamoDB mock
        mock_dynamo.append_audit.assert_called_once()
        audit_args = mock_dynamo.append_audit.call_args
        # append_audit(tenant_id, "erasure", {audit_dict})
        audit = audit_args[0][2]

        assert "content_hmac" in audit, (
            "Erasure audit record must include content_hmac for tamper evidence"
        )
        assert len(audit["content_hmac"]) == 64, (
            "content_hmac must be a 64-char SHA-256 hex digest"
        )
        assert "hmac_key_version" in audit, (
            "Erasure audit record must include hmac_key_version for key rotation"
        )
        assert audit["hmac_key_version"] == "v1"

    @patch("contract_agent.handler._get_chromadb_client")
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_erasure_hmac_is_deterministic(self, mock_s3, mock_get_dynamo_store,
                                           mock_pii_cls, mock_chroma):
        """The same erasure (same subject_id + tenant_id) must produce
        the same HMAC, proving it is derived from identity fields, not
        random or timestamp-based."""
        from contract_agent.handler import erasure_handler

        hmacs = []
        for _ in range(2):
            mock_pii = MagicMock()
            mock_pii.table.query.return_value = {"Items": []}
            mock_pii.delete_by_subject_ids.return_value = 0
            mock_pii_cls.return_value = mock_pii

            mock_dynamo = MagicMock()
            mock_dynamo.table.query.return_value = {
                "Items": [], "LastEvaluatedKey": None,
            }
            mock_get_dynamo_store.return_value = mock_dynamo
            mock_chroma.return_value = MagicMock()

            event = _make_erasure_event(
                subject_id="subj-uuid-123", tenant_id="tenant_abc", role="admin"
            )
            erasure_handler(event, None)
            audit = mock_dynamo.append_audit.call_args[0][2]
            hmacs.append(audit["content_hmac"])

        assert hmacs[0] == hmacs[1], (
            "HMAC must be deterministic for the same identity fields"
        )


# =============================================================
# S3 audit log — GDPR Art.17 CloudWatch traceability
# =============================================================


class TestErasureS3AuditLog:
    """Each successful S3 deletion must emit exactly one INFO audit line
    naming the subject hash, file hash, and tenant — never raw PII."""

    @patch("contract_agent.handler._s3_client")
    def test_audit_line_emitted_on_successful_delete(self, mock_s3, caplog):
        """One INFO audit line per successful S3 delete, using hashed values."""
        import logging
        from contract_agent.handler import _erasure_delete_s3_objects
        from contract_agent.logging_utils import hash_filename

        subject_id = "subj-uuid-123"
        source_file = "contract.pdf"
        tenant_id = "tenant_abc"

        expected_subject_hash = hash_filename(subject_id)
        expected_file_hash = hash_filename(source_file)

        with caplog.at_level(logging.INFO, logger="contract_agent.handler"):
            s3_deleted, errors = _erasure_delete_s3_objects(
                tenant_id, [source_file], subject_id
            )

        assert s3_deleted == 1
        assert errors == []

        audit_records = [
            r for r in caplog.records
            if "Erasure: removed document" in r.getMessage()
        ]
        assert len(audit_records) == 1, (
            f"Expected exactly 1 audit line, got {len(audit_records)}: {caplog.text}"
        )
        msg = audit_records[0].getMessage()
        assert f"subject={expected_subject_hash}" in msg
        assert f"file={expected_file_hash}" in msg
        assert f"tenant={tenant_id}" in msg
        assert subject_id not in msg, "Raw subject_id must not appear in log"
        assert source_file not in msg, "Raw filename must not appear in log"
