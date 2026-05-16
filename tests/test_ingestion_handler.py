"""
Tests for ingestion_handler in handler.py.

Verifies SQS → S3 event parsing, tenant_id extraction, consent checking,
PII store adapter, and tmp file cleanup.

Run from project root:
    python -m pytest tests/test_ingestion_handler.py -v
"""

import json
import os
import pytest
from unittest.mock import patch, MagicMock, ANY
from collections import namedtuple


# T135 — Ingestion now acquires the upload-lock before downloading from
# S3. Existing tests pre-date T135 and don't mock the lock. Install a
# default "acquire succeeds, release succeeds" stub at module scope so
# the existing happy-path tests are unchanged. Tests that need
# acquire-failure / backoff-exhaustion semantics overlay this via a
# fresh patch inside the test body.
@pytest.fixture(autouse=True)
def _default_acquirable_upload_lock(monkeypatch):
    stub_lock = MagicMock()
    stub_lock.acquire.return_value = True  # always acquired
    stub_lock.release.return_value = True  # always released
    monkeypatch.setattr(
        "contract_agent.handler.get_upload_lock", lambda: stub_lock
    )
    # Make in-Lambda backoff sleep instant for any test that exercises
    # the retry loop without overriding _INGESTION_LOCK_RETRY_SLEEPS_S.
    monkeypatch.setattr(
        "contract_agent.handler._INGESTION_LOCK_RETRY_SLEEPS_S",
        (0, 0, 0),
    )
    yield stub_lock

# Mock upload validation results to avoid filesystem access in handler tests
_MockValidationOK = namedtuple("ValidationResult", ["valid", "reason", "file_size", "detected_mime"])(
    True, "", 1000, ""  # C-05: detected_mime is empty string on success
)
_MockScanOK = namedtuple("ScanResult", ["clean", "threat", "scanner"])(True, None, "none")


# ---- Helpers ----

def _make_sqs_event(bucket=None, key="tenant_abc/contracts/doc.pdf"):
    # C-06: bucket must match S3_BUCKET config to pass validation
    if bucket is None:
        from contract_agent.config import S3_BUCKET
        bucket = S3_BUCKET
    """Build a realistic SQS event wrapping an S3 notification."""
    s3_notification = {
        "Records": [{
            "s3": {
                "bucket": {"name": bucket},
                "object": {"key": key},
            }
        }]
    }
    return {
        "Records": [{
            "body": json.dumps(s3_notification),
        }]
    }


def _mock_s3_client():
    """Create a mock S3 client with download_file and head_object."""
    client = MagicMock()
    client.head_object.return_value = {
        "Metadata": {
            "book_type": "silver",
            "document_type": "CONTRACT",
            "edition_year": "2017",
            "design_part": "",
            "sensitivity_level": "2",
            "copyright_consent_ref": "",
        }
    }
    return client


# =============================================================
# TenantScopedPiiStore adapter
# =============================================================


class TestTenantScopedPiiStore:
    """Tests for the PII store adapter that binds tenant_id."""

    def test_save_mappings_forwards_tenant_id(self):
        """Adapter passes tenant_id as third arg to DynamoPiiStore.save_mappings."""
        from contract_agent.handler import TenantScopedPiiStore

        inner = MagicMock()
        adapter = TenantScopedPiiStore(inner, "tenant_xyz")
        adapter.save_mappings("doc.pdf", [{"uuid": "abc", "label": "PERSON"}])

        inner.save_mappings.assert_called_once_with(
            "doc.pdf", [{"uuid": "abc", "label": "PERSON"}], "tenant_xyz"
        )

    def test_get_mappings_forwards_tenant_id(self):
        from contract_agent.handler import TenantScopedPiiStore

        inner = MagicMock()
        inner.get_mappings.return_value = [{"uuid": "abc"}]
        adapter = TenantScopedPiiStore(inner, "tenant_xyz")
        result = adapter.get_mappings("doc.pdf")

        inner.get_mappings.assert_called_once_with("doc.pdf", "tenant_xyz")
        assert result == [{"uuid": "abc"}]

    def test_delete_by_subject_ids_handles_arg_order(self):
        """DynamoPiiStore.delete_by_subject_ids takes (tenant_id, uuids) — adapter must invert."""
        from contract_agent.handler import TenantScopedPiiStore

        inner = MagicMock()
        inner.delete_by_subject_ids.return_value = 3
        adapter = TenantScopedPiiStore(inner, "tenant_xyz")
        result = adapter.delete_by_subject_ids(["uuid1", "uuid2"])

        inner.delete_by_subject_ids.assert_called_once_with("tenant_xyz", ["uuid1", "uuid2"])
        assert result == 3

    def test_delete_file_mappings_forwards_tenant_id(self):
        from contract_agent.handler import TenantScopedPiiStore

        inner = MagicMock()
        adapter = TenantScopedPiiStore(inner, "tenant_xyz")
        adapter.delete_file_mappings("doc.pdf")

        inner.delete_file_mappings.assert_called_once_with("doc.pdf", "tenant_xyz")


# =============================================================
# ingestion_handler
# =============================================================


class TestIngestionHandler:
    """Tests for the SQS-triggered ingestion handler."""

    @patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK)
    @patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK)
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler.ingest_file")
    @patch("contract_agent.handler._s3_client")
    def test_happy_path(self, mock_s3, mock_ingest, mock_get_dynamo_store, mock_pii_cls,
                        mock_validate, mock_scan):
        """Full successful ingestion: parse event → download → ingest → cleanup."""
        from contract_agent.handler import ingestion_handler

        mock_s3.head_object.return_value = _mock_s3_client().head_object.return_value
        mock_ingest.return_value = {"file": "doc.pdf", "status": "ingested", "chunks": 10}

        event = _make_sqs_event(key="tenant_abc/contracts/doc.pdf")
        result = ingestion_handler(event, None)

        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["status"] == "ingested"

        # Verify S3 download was called with correct bucket/key (H-08: tmp path is unique now)
        mock_s3.download_file.assert_called_once()
        dl_args = mock_s3.download_file.call_args[0]
        assert dl_args[1] == "tenant_abc/contracts/doc.pdf"
        assert dl_args[2].endswith("_doc.pdf")
        # Verify ingest_file was called with correct tenant_id
        mock_ingest.assert_called_once()
        call_kwargs = mock_ingest.call_args
        assert call_kwargs.kwargs.get("tenant_id") == "tenant_abc"

    @patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK)
    @patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK)
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler.ingest_file")
    @patch("contract_agent.handler._s3_client")
    def test_extracts_tenant_from_s3_key(self, mock_s3, mock_ingest, mock_get_dynamo_store, mock_pii_cls,
                                          mock_validate, mock_scan):
        """Tenant ID is the first path segment of the S3 key."""
        from contract_agent.handler import ingestion_handler

        mock_s3.head_object.return_value = _mock_s3_client().head_object.return_value
        mock_ingest.return_value = {"file": "x.pdf", "status": "ingested"}

        event = _make_sqs_event(key="tenant_123/level_0/subdir/x.pdf")
        result = ingestion_handler(event, None)
        assert result["statusCode"] == 200

        call_kwargs = mock_ingest.call_args
        assert call_kwargs.kwargs.get("tenant_id") == "tenant_123"

    @patch("contract_agent.handler._s3_client")
    def test_validates_tenant_id(self, mock_s3):
        """Path traversal in S3 key tenant prefix is rejected."""
        from contract_agent.handler import ingestion_handler

        event = _make_sqs_event(key="../etc/passwd/doc.pdf")
        result = ingestion_handler(event, None)
        assert result["statusCode"] == 500
        # H-05: error message is generic now, no leaked details
        assert "error" in json.loads(result["body"])

    @patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK)
    @patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK)
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler.ingest_file")
    @patch("contract_agent.handler._s3_client")
    def test_reads_s3_metadata(self, mock_s3, mock_ingest, mock_get_dynamo_store, mock_pii_cls,
                                mock_validate, mock_scan):
        """S3 object metadata flows into ingestion_meta dict."""
        from contract_agent.handler import ingestion_handler

        mock_s3.head_object.return_value = _mock_s3_client().head_object.return_value
        mock_ingest.return_value = {"file": "doc.pdf", "status": "ingested"}

        event = _make_sqs_event()
        ingestion_handler(event, None)

        call_kwargs = mock_ingest.call_args.kwargs
        meta = call_kwargs["ingestion_meta"]
        assert meta["book_type"] == "silver"
        assert meta["document_type"] == "CONTRACT"
        assert meta["edition_year"] == "2017"
        assert call_kwargs["sensitivity_level"] == 2

    @patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK)
    @patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK)
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler.ingest_file")
    @patch("contract_agent.handler._s3_client")
    @patch("contract_agent.handler.os.path.exists", return_value=True)
    @patch("contract_agent.handler.os.remove")
    def test_cleans_up_tmp_on_success(self, mock_remove, mock_exists,
                                       mock_s3, mock_ingest, mock_get_dynamo_store, mock_pii_cls,
                                       mock_validate, mock_scan):
        """Temp file is deleted after successful ingestion."""
        from contract_agent.handler import ingestion_handler

        mock_s3.head_object.return_value = _mock_s3_client().head_object.return_value
        mock_ingest.return_value = {"file": "doc.pdf", "status": "ingested"}

        event = _make_sqs_event()
        ingestion_handler(event, None)
        # H-08: tmp path is now unique via tempfile.mkstemp, just verify cleanup happened
        mock_remove.assert_called_once()
        cleaned_path = mock_remove.call_args[0][0]
        assert "_doc.pdf" in cleaned_path

    @patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK)
    @patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK)
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler.ingest_file", side_effect=RuntimeError("parse error"))
    @patch("contract_agent.handler._s3_client")
    @patch("contract_agent.handler.os.path.exists", return_value=True)
    @patch("contract_agent.handler.os.remove")
    def test_cleans_up_tmp_on_failure(self, mock_remove, mock_exists,
                                       mock_s3, mock_ingest, mock_get_dynamo_store, mock_pii_cls,
                                       mock_validate, mock_scan):
        """Temp file is deleted even when ingest_file raises."""
        from contract_agent.handler import ingestion_handler

        mock_s3.head_object.return_value = _mock_s3_client().head_object.return_value

        event = _make_sqs_event()
        result = ingestion_handler(event, None)
        assert result["statusCode"] == 500
        mock_remove.assert_called_once()
        cleaned_path = mock_remove.call_args[0][0]
        assert "_doc.pdf" in cleaned_path


class TestConsentChecker:
    """Tests for the consent_checker closure built inside ingestion_handler."""

    def test_consent_checker_blocks_expired(self):
        """Consent with past expiry_date returns False."""
        from contract_agent.handler import ingestion_handler
        from contract_agent.state.dynamo_store import DynamoStore

        # We test the consent_checker logic directly via the ingestion flow
        # by mocking get_design_consent to return expired consent
        with patch("contract_agent.handler.get_dynamo_store") as mock_cls:
            mock_store = MagicMock()
            mock_store.get_design_consent.return_value = {
                "consent_verified": True,
                "expiry_date": "2020-01-01",  # Expired
            }
            mock_cls.return_value = mock_store

            with patch("contract_agent.handler.ingest_file") as mock_ingest, \
                 patch("contract_agent.handler._s3_client") as mock_s3, \
                 patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK), \
                 patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK):

                mock_s3.head_object.return_value = {
                    "Metadata": {
                        "book_type": "silver",
                        "document_type": "DESIGN",
                        "design_part": "arch",
                        "sensitivity_level": "0",
                    }
                }

                mock_ingest.return_value = {
                    "file": "design.pdf",
                    "status": "rejected_no_consent",
                }

                event = _make_sqs_event(key="tenant_abc/designs/design.pdf")
                ingestion_handler(event, None)

                # Verify consent_checker was passed and ingest_file was called
                mock_ingest.assert_called_once()
                call_kwargs = mock_ingest.call_args.kwargs
                checker = call_kwargs["consent_checker"]
                # Call the checker directly — it should return False for expired consent
                assert checker("arch") is False

    def test_consent_checker_allows_valid(self):
        """Valid consent (verified=True, future expiry) returns True."""
        with patch("contract_agent.handler.get_dynamo_store") as mock_cls:
            mock_store = MagicMock()
            mock_store.get_design_consent.return_value = {
                "consent_verified": True,
                "expiry_date": "2099-12-31",
            }
            mock_cls.return_value = mock_store

            with patch("contract_agent.handler.ingest_file") as mock_ingest, \
                 patch("contract_agent.handler._s3_client") as mock_s3, \
                 patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK), \
                 patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK):

                mock_s3.head_object.return_value = _mock_s3_client().head_object.return_value
                mock_ingest.return_value = {"file": "d.pdf", "status": "ingested"}

                event = _make_sqs_event()
                from contract_agent.handler import ingestion_handler
                ingestion_handler(event, None)

                checker = mock_ingest.call_args.kwargs["consent_checker"]
                assert checker("struct") is True

    def test_consent_checker_blocks_unverified(self):
        """Consent with consent_verified=False returns False."""
        with patch("contract_agent.handler.get_dynamo_store") as mock_cls:
            mock_store = MagicMock()
            mock_store.get_design_consent.return_value = {
                "consent_verified": False,
                "expiry_date": "2099-12-31",
            }
            mock_cls.return_value = mock_store

            with patch("contract_agent.handler.ingest_file") as mock_ingest, \
                 patch("contract_agent.handler._s3_client") as mock_s3, \
                 patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK), \
                 patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK):

                mock_s3.head_object.return_value = _mock_s3_client().head_object.return_value
                mock_ingest.return_value = {"file": "d.pdf", "status": "ingested"}

                event = _make_sqs_event()
                from contract_agent.handler import ingestion_handler
                ingestion_handler(event, None)

                checker = mock_ingest.call_args.kwargs["consent_checker"]
                assert checker("mep") is False
