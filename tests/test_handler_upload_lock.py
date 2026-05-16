"""
T135 — tests for upload-lock wire-up in handler.py.

These tests verify the load-bearing behaviors of T135 (S21 WU-#2):
the Query path's PHASE-1 + PHASE-3 lock check (design § 4.5), the
Ingestion path's acquire + try/finally + in-Lambda backoff retry
(design § 4.6), and the Erasure path's acquire + 503-on-held + finally
release (design § 4.7). Also pins the P01 retry-config closure of the
T133 Pass-1 perf finding.

Run from claude_architect_lab/:
    python3 -m pytest tests/test_handler_upload_lock.py -v

What these tests verify (one named contract per class):

  TestQueryPhase1            — PHASE 1 lock-held → 503 with correct
                                Retry-After clamping + JSON body shape;
                                free → handler proceeds; ClientError
                                → 503 with error="lock_check_failed"
  TestQueryPhase3            — PHASE 3 TOCTOU re-check: lock acquired
                                between PHASE 1 + PHASE 2 → 503 with
                                error="upload_in_progress_after_handle_open";
                                ClientError → 503 with
                                error="lock_check_failed_at_phase_3"
  TestQueryRetryAfterClamp   — Retry-After header clamped to [5, 60]
                                regardless of estimated_release_s value
  TestIngestionLockWireUp    — acquire/release happy path; concurrent
                                ingestion sees acquire=False after the
                                in-Lambda backoff exhausts and raises
                                UploadLockHeldException; mid-flight
                                exception releases the lock
  TestIngestionBackoff       — backoff loop succeeds on a later attempt;
                                exhausted backoff raises and SQS
                                redelivers (the finally block runs)
  TestErasureLockWireUp      — Erasure 503 on lock-held; finally release
                                runs even on exception during cross-
                                store deletion; ClientError on acquire
                                returns 503 with lock_check_failed
  TestTenantIdProvenanceAST  — AST-detectable invariant: the Query +
                                Erasure handler call paths derive
                                tenant_id ONLY from the authorizer
                                context — never from request body /
                                query string / path parameter / cookie.
                                Adapts the DEC-026 AST-walker pattern.
  TestP01RetryConfig         — UploadLock's lazy boto3.resource call
                                attaches the bounded-retry Config
                                (retries=2, connect_timeout=2,
                                read_timeout=2).

The most load-bearing classes for the audit are TestTenantIdProvenanceAST
(static guarantee against the tenant-isolation bypass surface) and
TestQueryPhase3 (closes the design-explicit TOCTOU window between PHASE
1 lock-check success and SQLite handle open).
"""

import ast
import inspect
import json
import secrets
import time
import pytest
import botocore.exceptions
from unittest.mock import patch, MagicMock

import contract_agent.config as _cfg
import contract_agent.handler as _handler_mod


# ---- HMAC key fixture (same pattern as test_handler.py) ----
_TEST_HMAC_KEY = secrets.token_bytes(32)


@pytest.fixture(autouse=True)
def _install_test_hmac_key(monkeypatch):
    monkeypatch.setattr(_cfg, "_cached_audit_hmac_key", None)
    monkeypatch.setattr(_cfg, "get_audit_hmac_key", lambda: _TEST_HMAC_KEY)
    yield
    monkeypatch.setattr(_cfg, "_cached_audit_hmac_key", None)


# Default metadata returned by mocked handle_message so audit-record
# construction doesn't fall over.
_DEFAULT_METADATA = {
    "tier": "TIER 1",
    "tools_called": ["search_contract"],
    "prompt_version": "v1",
}


def _make_event(tenant_id="tenant-alpha", session_id="sess-1",
                message="hello", body_tenant_id=None):
    """Build a Lambda event with optional body-level tenant_id (which
    MUST be ignored — see TestTenantIdProvenanceAST)."""
    body = {"message": message, "session_id": session_id}
    if body_tenant_id is not None:
        body["tenant_id"] = body_tenant_id
    return {
        "body": json.dumps(body),
        "requestContext": {
            "authorizer": {
                "tenant_id": tenant_id,
                "role": "viewer",
            }
        },
    }


def _client_error(code: str) -> botocore.exceptions.ClientError:
    """Build a synthetic boto3 ClientError with the given error Code."""
    return botocore.exceptions.ClientError(
        error_response={
            "Error": {
                "Code": code,
                "Message": f"simulated {code}",
            }
        },
        operation_name="GetItem",
    )


# =============================================================
# Query path — PHASE 1 lock check (design § 4.5)
# =============================================================


class TestQueryPhase1:
    """PHASE 1 lock-check: BEFORE opening ChromaDB, check the lock; on
    held → 503; on ClientError → 503 with lock_check_failed."""

    @patch("contract_agent.handler.handle_message",
           return_value=("response", [], _DEFAULT_METADATA))
    @patch("contract_agent.handler.ContractSource")
    @patch("contract_agent.handler.get_store")
    @patch("contract_agent.handler.RUNTIME", "lambda")
    def test_phase1_503_when_lock_held(
        self, mock_store_factory, mock_cs, mock_handle, monkeypatch,
    ):
        """Lock held by an ingestion → 503 + Retry-After + correct body.
        Contract: design § 4.5 PHASE-1 branch."""
        mock_store = MagicMock()
        mock_store_factory.return_value = mock_store

        stub_lock = MagicMock()
        stub_lock.check.return_value = {
            "held_by_function": "ingestion",
            "acquired_at": int(time.time()) - 5,
            "expires_at": int(time.time()) + 27,
            "estimated_release_s": 27,
        }
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        result = _handler_mod.lambda_handler(_make_event(), None)

        assert result["statusCode"] == 503
        # Retry-After clamped to [5, 60] — 27 is in-range.
        assert result["headers"]["Retry-After"] == "27"
        assert result["headers"]["Content-Type"] == "application/json"
        body = json.loads(result["body"])
        assert body["error"] == "upload_in_progress"
        assert body["tenant_id"] == "tenant-alpha"
        assert body["estimated_release_s"] == 27
        assert body["holder"] == "ingestion"
        # PHASE 1 short-circuits BEFORE ContractSource construction —
        # asserts that the read transaction was NOT opened (DELETE-mode
        # SQLite is the rationale; we don't want to take an OS shared
        # lock under a writer).
        mock_cs.assert_not_called()
        mock_store.load_session.assert_not_called()
        mock_handle.assert_not_called()

    @patch("contract_agent.handler.handle_message",
           return_value=("response", [], _DEFAULT_METADATA))
    @patch("contract_agent.handler.ContractSource")
    @patch("contract_agent.handler.get_store")
    @patch("contract_agent.handler.RUNTIME", "lambda")
    def test_phase1_proceeds_when_lock_free(
        self, mock_store_factory, mock_cs, mock_handle, monkeypatch,
    ):
        """Lock free (check returns None) → handler proceeds past PHASE 1
        and calls handle_message. Contract: design § 4.5 happy path."""
        mock_store = MagicMock()
        mock_store.load_session.return_value = []
        mock_store.get_tenant_config.return_value = None
        mock_store_factory.return_value = mock_store

        stub_lock = MagicMock()
        stub_lock.check.return_value = None  # free
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        result = _handler_mod.lambda_handler(_make_event(), None)
        assert result["statusCode"] == 200
        # PHASE 1 + PHASE 3 = 2 check calls on the happy path.
        assert stub_lock.check.call_count == 2
        mock_handle.assert_called_once()

    @patch("contract_agent.handler.handle_message",
           return_value=("response", [], _DEFAULT_METADATA))
    @patch("contract_agent.handler.ContractSource")
    @patch("contract_agent.handler.get_store")
    @patch("contract_agent.handler.RUNTIME", "lambda")
    def test_phase1_503_on_client_error(
        self, mock_store_factory, mock_cs, mock_handle, monkeypatch,
    ):
        """DynamoDB ClientError at PHASE 1 → 503 with
        error="lock_check_failed" (NOT 500 — design § 4.5 + § 4.8
        fail-closed). Contract: never serve a read under uncertainty."""
        mock_store = MagicMock()
        mock_store_factory.return_value = mock_store

        stub_lock = MagicMock()
        stub_lock.check.side_effect = _client_error("ThrottlingException")
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        result = _handler_mod.lambda_handler(_make_event(), None)
        assert result["statusCode"] == 503
        body = json.loads(result["body"])
        assert body["error"] == "lock_check_failed"
        # Default Retry-After when estimated_release_s is unknown.
        assert result["headers"]["Retry-After"] == "30"
        # Handler aborted BEFORE opening the read transaction.
        mock_cs.assert_not_called()
        mock_handle.assert_not_called()


# =============================================================
# Query path — PHASE 3 TOCTOU re-check (design § 4.5)
# =============================================================


class TestQueryPhase3:
    """PHASE 3 re-check closes the TOCTOU window between PHASE 1 success
    and the SQLite handle being opened. The check() returns None at
    PHASE 1, then a held state at PHASE 3 — simulating an Ingestion
    writer that landed in the gap."""

    @patch("contract_agent.handler.handle_message",
           return_value=("response", [], _DEFAULT_METADATA))
    @patch("contract_agent.handler.ContractSource")
    @patch("contract_agent.handler.get_store")
    @patch("contract_agent.handler.RUNTIME", "lambda")
    def test_phase3_503_when_lock_acquired_during_handle_open(
        self, mock_store_factory, mock_cs, mock_handle, monkeypatch,
    ):
        """PHASE 1 sees free, PHASE 3 sees held → 503 with the design's
        upload_in_progress_after_handle_open error code. Contract:
        design § 4.5 PHASE 3 explicit."""
        mock_store = MagicMock()
        mock_store.load_session.return_value = []
        mock_store.get_tenant_config.return_value = None
        mock_store_factory.return_value = mock_store

        stub_lock = MagicMock()
        # First call: free. Second call: held by ingestion.
        stub_lock.check.side_effect = [
            None,
            {
                "held_by_function": "ingestion",
                "acquired_at": int(time.time()) - 2,
                "expires_at": int(time.time()) + 40,
                "estimated_release_s": 40,
            },
        ]
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        result = _handler_mod.lambda_handler(_make_event(), None)

        assert result["statusCode"] == 503
        assert result["headers"]["Retry-After"] == "40"
        body = json.loads(result["body"])
        assert body["error"] == "upload_in_progress_after_handle_open"
        assert body["tenant_id"] == "tenant-alpha"
        assert body["estimated_release_s"] == 40
        # ContractSource WAS constructed (PHASE 2 happened) but the
        # query did NOT run — PHASE 3 caught the race.
        mock_cs.assert_called_once()
        mock_handle.assert_not_called()

    @patch("contract_agent.handler.handle_message",
           return_value=("response", [], _DEFAULT_METADATA))
    @patch("contract_agent.handler.ContractSource")
    @patch("contract_agent.handler.get_store")
    @patch("contract_agent.handler.RUNTIME", "lambda")
    def test_phase3_503_on_client_error(
        self, mock_store_factory, mock_cs, mock_handle, monkeypatch,
    ):
        """PHASE 1 succeeds (free), PHASE 3 raises ClientError → 503
        with the distinct error code lock_check_failed_at_phase_3 so
        operator monitoring can distinguish PHASE-1 vs PHASE-3 DynamoDB
        outages. Contract: design § 4.5 PHASE 3 + § 4.8 fail-closed."""
        mock_store = MagicMock()
        mock_store.load_session.return_value = []
        mock_store.get_tenant_config.return_value = None
        mock_store_factory.return_value = mock_store

        stub_lock = MagicMock()
        stub_lock.check.side_effect = [
            None,
            _client_error("ProvisionedThroughputExceededException"),
        ]
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        result = _handler_mod.lambda_handler(_make_event(), None)
        assert result["statusCode"] == 503
        body = json.loads(result["body"])
        assert body["error"] == "lock_check_failed_at_phase_3"
        assert result["headers"]["Retry-After"] == "30"
        mock_handle.assert_not_called()


# =============================================================
# Retry-After clamping (design § 4.5)
# =============================================================


class TestQueryRetryAfterClamp:
    """Retry-After header MUST be clamped to [5, 60] regardless of the
    estimated_release_s value. Contract: design § 4.5 — never less than
    5s (avoids retry storms), never more than 60s (frontend stays
    responsive)."""

    @patch("contract_agent.handler.handle_message",
           return_value=("response", [], _DEFAULT_METADATA))
    @patch("contract_agent.handler.ContractSource")
    @patch("contract_agent.handler.get_store")
    @patch("contract_agent.handler.RUNTIME", "lambda")
    def test_retry_after_clamps_to_5_when_below_floor(
        self, mock_store_factory, mock_cs, mock_handle, monkeypatch,
    ):
        """estimated_release_s=1 → Retry-After: 5 (floor)."""
        mock_store = MagicMock()
        mock_store_factory.return_value = mock_store
        stub_lock = MagicMock()
        stub_lock.check.return_value = {
            "held_by_function": "ingestion",
            "acquired_at": int(time.time()),
            "expires_at": int(time.time()) + 1,
            "estimated_release_s": 1,
        }
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )
        result = _handler_mod.lambda_handler(_make_event(), None)
        assert result["statusCode"] == 503
        assert result["headers"]["Retry-After"] == "5"

    @patch("contract_agent.handler.handle_message",
           return_value=("response", [], _DEFAULT_METADATA))
    @patch("contract_agent.handler.ContractSource")
    @patch("contract_agent.handler.get_store")
    @patch("contract_agent.handler.RUNTIME", "lambda")
    def test_retry_after_clamps_to_60_when_above_cap(
        self, mock_store_factory, mock_cs, mock_handle, monkeypatch,
    ):
        """estimated_release_s=900 → Retry-After: 60 (cap)."""
        mock_store = MagicMock()
        mock_store_factory.return_value = mock_store
        stub_lock = MagicMock()
        stub_lock.check.return_value = {
            "held_by_function": "ingestion",
            "acquired_at": int(time.time()),
            "expires_at": int(time.time()) + 900,
            "estimated_release_s": 900,
        }
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )
        result = _handler_mod.lambda_handler(_make_event(), None)
        assert result["statusCode"] == 503
        assert result["headers"]["Retry-After"] == "60"

    @patch("contract_agent.handler.handle_message",
           return_value=("response", [], _DEFAULT_METADATA))
    @patch("contract_agent.handler.ContractSource")
    @patch("contract_agent.handler.get_store")
    @patch("contract_agent.handler.RUNTIME", "lambda")
    def test_retry_after_passes_through_in_range(
        self, mock_store_factory, mock_cs, mock_handle, monkeypatch,
    ):
        """estimated_release_s=30 → Retry-After: 30 (unchanged)."""
        mock_store = MagicMock()
        mock_store_factory.return_value = mock_store
        stub_lock = MagicMock()
        stub_lock.check.return_value = {
            "held_by_function": "erasure",
            "acquired_at": int(time.time()),
            "expires_at": int(time.time()) + 30,
            "estimated_release_s": 30,
        }
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )
        result = _handler_mod.lambda_handler(_make_event(), None)
        assert result["statusCode"] == 503
        assert result["headers"]["Retry-After"] == "30"


# =============================================================
# Ingestion path — lock wire-up (design § 4.6)
# =============================================================


# Mock validation results — same shape as test_ingestion_handler.py
from collections import namedtuple
_MockValidationOK = namedtuple(
    "ValidationResult", ["valid", "reason", "file_size", "detected_mime"]
)(True, "", 1000, "")
_MockScanOK = namedtuple("ScanResult", ["clean", "threat", "scanner"])(
    True, None, "none"
)


def _make_sqs_event(key="tenant_abc/contracts/doc.pdf"):
    from contract_agent.config import S3_BUCKET
    s3_notification = {
        "Records": [{
            "s3": {
                "bucket": {"name": S3_BUCKET},
                "object": {"key": key},
            }
        }]
    }
    return {
        "Records": [{
            "body": json.dumps(s3_notification),
        }]
    }


def _mock_s3_head_metadata():
    return {
        "Metadata": {
            "book_type": "silver",
            "document_type": "CONTRACT",
            "edition_year": "2017",
            "design_part": "",
            "sensitivity_level": "2",
            "copyright_consent_ref": "",
        }
    }


class _FakeContext:
    """Minimal Lambda context substitute carrying aws_request_id."""
    def __init__(self, request_id="req-test-1"):
        self.aws_request_id = request_id


class TestIngestionLockWireUp:
    """Ingestion acquire / try / finally release pattern (design § 4.6)."""

    @patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK)
    @patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK)
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler.ingest_file")
    @patch("contract_agent.handler._s3_client")
    def test_happy_path_acquires_and_releases(
        self, mock_s3, mock_ingest, mock_get_dynamo_store,
        mock_pii_cls, mock_validate, mock_scan, monkeypatch,
    ):
        """Lock acquired before download, released after ingestion."""
        mock_s3.head_object.return_value = _mock_s3_head_metadata()
        mock_ingest.return_value = {"status": "ingested"}

        stub_lock = MagicMock()
        stub_lock.acquire.return_value = True
        stub_lock.release.return_value = True
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        ctx = _FakeContext(request_id="req-test-happy")
        result = _handler_mod.ingestion_handler(
            _make_sqs_event(), ctx,
        )
        assert result["statusCode"] == 200
        # Acquire was called with the right kwargs
        stub_lock.acquire.assert_called_once()
        call_kwargs = stub_lock.acquire.call_args.kwargs
        assert call_kwargs["tenant_id"] == "tenant_abc"
        assert call_kwargs["request_id"] == "req-test-happy"
        assert call_kwargs["function_name"] == "ingestion"
        # Release was called on the success path
        stub_lock.release.assert_called_once_with(
            "tenant_abc", "req-test-happy"
        )

    @patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK)
    @patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK)
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler.ingest_file",
           side_effect=RuntimeError("simulated mid-flight failure"))
    @patch("contract_agent.handler._s3_client")
    def test_release_runs_on_mid_flight_exception(
        self, mock_s3, mock_ingest, mock_get_dynamo_store,
        mock_pii_cls, mock_validate, mock_scan, monkeypatch,
    ):
        """Mid-flight exception still releases the lock (finally semantic).
        Contract: design § 4.6 — lock release MUST happen on every path
        out, including unhandled exceptions."""
        mock_s3.head_object.return_value = _mock_s3_head_metadata()

        stub_lock = MagicMock()
        stub_lock.acquire.return_value = True
        stub_lock.release.return_value = True
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        ctx = _FakeContext(request_id="req-test-failexc")
        result = _handler_mod.ingestion_handler(
            _make_sqs_event(), ctx,
        )
        # The mid-flight exception is wrapped in a 500
        assert result["statusCode"] == 500
        # Lock was still released
        stub_lock.release.assert_called_once_with(
            "tenant_abc", "req-test-failexc"
        )

    @patch("contract_agent.handler._s3_client")
    def test_no_release_when_acquire_never_succeeded(
        self, mock_s3, monkeypatch,
    ):
        """A malformed S3 event (bucket mismatch) fails BEFORE acquire().
        The finally block must NOT call release() — that would log a
        spurious 'held by another holder' warning. Contract: the
        lock_acquired flag in the handler gates the release."""
        stub_lock = MagicMock()
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )
        # Use a bucket name that doesn't match S3_BUCKET → ValueError
        # is raised pre-acquire.
        s3_notification = {
            "Records": [{
                "s3": {
                    "bucket": {"name": "wrong-bucket-name"},
                    "object": {"key": "tenant_abc/doc.pdf"},
                }
            }]
        }
        evt = {
            "Records": [{
                "body": json.dumps(s3_notification),
            }]
        }

        ctx = _FakeContext(request_id="req-test-prefail")
        result = _handler_mod.ingestion_handler(evt, ctx)
        assert result["statusCode"] == 500
        stub_lock.acquire.assert_not_called()
        stub_lock.release.assert_not_called()


# =============================================================
# Ingestion path — in-Lambda backoff retry (design § 4.6)
# =============================================================


class TestIngestionBackoff:
    """In-Lambda 4-attempt backoff retry (design § 4.6). 5s+15s+45s
    sleeps between attempts. On exhaustion → UploadLockHeldException
    raised → SQS event-source-mapping redelivers."""

    @patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK)
    @patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK)
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler.ingest_file")
    @patch("contract_agent.handler._s3_client")
    def test_backoff_succeeds_after_transient_block(
        self, mock_s3, mock_ingest, mock_get_dynamo_store,
        mock_pii_cls, mock_validate, mock_scan, monkeypatch,
    ):
        """Lock is held on attempts 1 and 2, then released; attempt 3
        succeeds. Contract: design § 4.6 — converts cross-Lambda SQS
        round-trip into a same-invocation acquire when contention
        resolves within the 65s budget."""
        # Sleep instant — monkeypatched at module level by conftest /
        # the autouse fixture in test_ingestion_handler is not active
        # here, so we set it directly.
        monkeypatch.setattr(
            "contract_agent.handler._INGESTION_LOCK_RETRY_SLEEPS_S",
            (0, 0, 0),
        )

        mock_s3.head_object.return_value = _mock_s3_head_metadata()
        mock_ingest.return_value = {"status": "ingested"}

        stub_lock = MagicMock()
        # 2 failures, then success on the 3rd attempt
        stub_lock.acquire.side_effect = [False, False, True]
        stub_lock.release.return_value = True
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        ctx = _FakeContext(request_id="req-test-backoff-succ")
        result = _handler_mod.ingestion_handler(_make_sqs_event(), ctx)
        assert result["statusCode"] == 200
        # acquire() was called 3 times (1 fail + 1 fail + 1 success)
        assert stub_lock.acquire.call_count == 3
        # And the release ran on the success
        stub_lock.release.assert_called_once_with(
            "tenant_abc", "req-test-backoff-succ"
        )

    @patch("contract_agent.handler._s3_client")
    def test_backoff_exhausted_raises_upload_lock_held_exception(
        self, mock_s3, monkeypatch,
    ):
        """All 4 acquire attempts fail → UploadLockHeldException raises.
        Contract: design § 4.6 exhaustion path; SQS redelivers via
        event-source-mapping. The exception propagates out so SQS sees
        it (NOT wrapped in 500)."""
        monkeypatch.setattr(
            "contract_agent.handler._INGESTION_LOCK_RETRY_SLEEPS_S",
            (0, 0, 0),
        )

        stub_lock = MagicMock()
        stub_lock.acquire.return_value = False  # never acquires
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        from contract_agent.upload_lock import UploadLockHeldException
        ctx = _FakeContext(request_id="req-test-exhaust")
        with pytest.raises(UploadLockHeldException):
            _handler_mod.ingestion_handler(_make_sqs_event(), ctx)

        # All 4 attempts were made
        assert stub_lock.acquire.call_count == 4
        # No release — we never acquired
        stub_lock.release.assert_not_called()


# =============================================================
# Erasure path — lock wire-up (design § 4.7)
# =============================================================


def _make_erasure_event(subject_id="subj-uuid-123",
                         tenant_id="tenant_abc", role="admin"):
    return {
        "pathParameters": {"subject_id": subject_id},
        "requestContext": {
            "authorizer": {
                "tenant_id": tenant_id,
                "role": role,
            }
        },
    }


class TestErasureLockWireUp:
    """Erasure acquire + 503-on-held + finally release (design § 4.7)."""

    @patch("contract_agent.handler._get_chromadb_client")
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_503_when_acquire_returns_false(
        self, mock_s3, mock_get_dynamo_store, mock_pii_cls,
        mock_chroma, monkeypatch,
    ):
        """Lock held by Ingestion → acquire returns False → 503 with
        Retry-After. Contract: design § 4.7 — synchronous-API path; no
        in-Lambda retry; client retries via exponential backoff."""
        stub_lock = MagicMock()
        stub_lock.acquire.return_value = False  # held
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        ctx = _FakeContext(request_id="req-erase-held")
        result = _handler_mod.erasure_handler(
            _make_erasure_event(), ctx,
        )
        assert result["statusCode"] == 503
        body = json.loads(result["body"])
        assert body["error"] == "upload_in_progress"
        assert body["tenant_id"] == "tenant_abc"
        assert result["headers"]["Retry-After"] == "60"  # clamped
        # No release attempted — acquire never succeeded
        stub_lock.release.assert_not_called()
        # No deletion work executed
        mock_pii_cls.assert_not_called()
        mock_chroma.assert_not_called()

    @patch("contract_agent.handler._get_chromadb_client")
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_503_when_acquire_raises_client_error(
        self, mock_s3, mock_get_dynamo_store, mock_pii_cls,
        mock_chroma, monkeypatch,
    ):
        """acquire() raises ClientError (DynamoDB unavailable) → 503
        with error="lock_check_failed" (fail-closed). Contract: design
        § 4.8 — we never proceed with a write under uncertainty."""
        stub_lock = MagicMock()
        stub_lock.acquire.side_effect = _client_error("AccessDeniedException")
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        ctx = _FakeContext(request_id="req-erase-ce")
        result = _handler_mod.erasure_handler(
            _make_erasure_event(), ctx,
        )
        assert result["statusCode"] == 503
        body = json.loads(result["body"])
        assert body["error"] == "lock_check_failed"
        assert body["tenant_id"] == "tenant_abc"
        stub_lock.release.assert_not_called()
        mock_pii_cls.assert_not_called()

    @patch("contract_agent.handler._get_chromadb_client")
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_happy_path_acquires_and_releases(
        self, mock_s3, mock_get_dynamo_store, mock_pii_cls,
        mock_chroma, monkeypatch,
    ):
        """Successful erasure acquires the lock with max_duration=300s
        and releases it in finally. Contract: design § 4.9 — Erasure
        uses MAX_DURATION_S_ERASURE (300s) not Ingestion's 900s."""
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

        stub_lock = MagicMock()
        stub_lock.acquire.return_value = True
        stub_lock.release.return_value = True
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        ctx = _FakeContext(request_id="req-erase-happy")
        result = _handler_mod.erasure_handler(
            _make_erasure_event(), ctx,
        )
        assert result["statusCode"] == 200
        # Acquire was called with the erasure max_duration
        stub_lock.acquire.assert_called_once()
        call_kwargs = stub_lock.acquire.call_args.kwargs
        assert call_kwargs["tenant_id"] == "tenant_abc"
        assert call_kwargs["request_id"] == "req-erase-happy"
        assert call_kwargs["function_name"] == "erasure"
        # Erasure uses the shorter TTL per design § 4.9
        from contract_agent.upload_lock import MAX_DURATION_S_ERASURE
        assert call_kwargs["max_duration_s"] == MAX_DURATION_S_ERASURE
        # Release ran on success
        stub_lock.release.assert_called_once_with(
            "tenant_abc", "req-erase-happy"
        )

    @patch("contract_agent.handler._get_chromadb_client",
           side_effect=RuntimeError("mid-flight chroma failure"))
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_release_runs_on_mid_flight_exception(
        self, mock_s3, mock_get_dynamo_store, mock_pii_cls,
        mock_chroma, monkeypatch,
    ):
        """An exception inside the deletion pipeline still releases the
        lock. The erasure_handler's own try/except for individual steps
        already catches most failures; this test uses a synthetic
        mid-flight raise on ChromaDB client construction to exercise
        the finally release path."""
        mock_pii = MagicMock()
        mock_pii.table.query.return_value = {"Items": []}
        mock_pii.delete_by_subject_ids.return_value = 0
        mock_pii_cls.return_value = mock_pii
        mock_dynamo = MagicMock()
        mock_dynamo.table.query.return_value = {
            "Items": [], "LastEvaluatedKey": None,
        }
        mock_get_dynamo_store.return_value = mock_dynamo

        stub_lock = MagicMock()
        stub_lock.acquire.return_value = True
        stub_lock.release.return_value = True
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        ctx = _FakeContext(request_id="req-erase-midfail")
        result = _handler_mod.erasure_handler(
            _make_erasure_event(), ctx,
        )
        # ChromaDB step's per-step error handling absorbs the exception
        # into the errors list. With NO chunks / PII / S3 / external
        # deletions actually completing (all stores were empty + chroma
        # failed), the handler returns 500. The load-bearing assertion
        # for THIS test is that the lock was released regardless of
        # exit-status — the finally block ran.
        assert result["statusCode"] in (200, 500)
        stub_lock.release.assert_called_once_with(
            "tenant_abc", "req-erase-midfail"
        )


# =============================================================
# Tenant-ID provenance AST invariant (T135 — load-bearing)
# =============================================================


class TestTenantIdProvenanceAST:
    """AST-detectable invariant: the Query (lambda_handler) and Erasure
    (erasure_handler) functions in handler.py MUST extract tenant_id
    EXCLUSIVELY from the authorizer context. Reading tenant_id from
    request body, query string, path parameter, or cookie would let
    any authenticated user impersonate another tenant — a complete
    tenant-isolation bypass.

    The Ingestion handler is EXEMPT because its tenant_id comes from
    the S3 object key prefix (which was written by an authenticated
    upload at API-Gateway entry; once in S3 it's IAM-protected) —
    this is the design-intended provenance for SQS-triggered ingestion.
    See ingestion_handler's inline comment for the rationale.

    This test adapts the DEC-026 AST-walker pattern from
    tests/test_auth.py::TestDec026StandaloneInvariant. The detector
    looks for tenant_id-bound Assign / AnnAssign nodes inside
    lambda_handler / erasure_handler and verifies that the right-hand
    side is sourced from event["requestContext"]["authorizer"][...] —
    never from event["body"] / event["queryStringParameters"] /
    event["pathParameters"] / event["cookies"]."""

    # Surfaces whose values are caller-controlled (NOT acceptable as
    # tenant_id provenance for query / erasure handlers):
    _CALLER_CONTROLLED_KEYS = frozenset({
        "body", "queryStringParameters", "multiValueQueryStringParameters",
        "pathParameters", "cookies", "multiValueHeaders", "headers",
    })

    def _walks_into_subscript_chain(self, node):
        """Yield every Subscript node reached from `node` by walking
        through nested .value attributes. Catches deep accesses like
        event["a"]["b"]["c"]."""
        yield node
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Subscript):
            yield from self._walks_into_subscript_chain(node.value)

    def _is_event_subscript(self, node):
        """Return True if `node` is ``event[...]``."""
        return (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == "event"
        )

    def _subscript_first_key(self, node):
        """For ``event["X"]...``, return the literal "X" or None if
        the key is a non-constant expression."""
        if not self._is_event_subscript(node):
            return None
        slc = node.slice
        if isinstance(slc, ast.Constant) and isinstance(slc.value, str):
            return slc.value
        return None

    def _function_source(self, func_name: str) -> str:
        """Extract the source text of a top-level function in handler.py."""
        source = inspect.getsource(_handler_mod)
        module = ast.parse(source)
        for node in module.body:
            if isinstance(node, ast.FunctionDef) and node.name == func_name:
                return ast.get_source_segment(source, node)
        raise AssertionError(f"function {func_name!r} not found in handler.py")

    def _scan_for_unsafe_tenant_id_sources(self, func_source: str):
        """Walk the function AST. Look for assignments to a name
        containing 'tenant_id' (target name match) whose right-hand
        side comes from a caller-controlled event surface.
        Return list of (line_no, code_text) violations."""
        tree = ast.parse(func_source)
        violations = []

        for node in ast.walk(tree):
            # Look at any Subscript accessing `event[...]` and check
            # whether its first-key is a caller-controlled surface,
            # AND whether this subscript is being assigned to a name
            # containing "tenant_id".
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue

            # Target name(s)
            target_names = []
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        target_names.append(tgt.id)
            else:  # AnnAssign
                if isinstance(node.target, ast.Name):
                    target_names.append(node.target.id)

            if not any("tenant_id" in n for n in target_names):
                continue

            # The right-hand side: walk down any subscript chain to
            # find the originating event[...] access.
            rhs = node.value
            if rhs is None:
                continue
            # Find all event[...] subscript chains in the RHS
            for sub in ast.walk(rhs):
                if not self._is_event_subscript(sub):
                    continue
                key = self._subscript_first_key(sub)
                if key in self._CALLER_CONTROLLED_KEYS:
                    violations.append(
                        f"line {node.lineno}: tenant_id assigned from "
                        f"event[{key!r}] — caller-controlled surface"
                    )
        return violations

    def test_lambda_handler_has_no_caller_controlled_tenant_id(self):
        """lambda_handler (Query path) MUST NOT derive tenant_id from
        event["body"] / event["queryStringParameters"] /
        event["pathParameters"] / event["cookies"]."""
        src = self._function_source("lambda_handler")
        violations = self._scan_for_unsafe_tenant_id_sources(src)
        assert not violations, (
            f"TenantId-provenance violation in lambda_handler: {violations}"
        )

    def test_erasure_handler_has_no_caller_controlled_tenant_id(self):
        """erasure_handler MUST NOT derive tenant_id from
        event["body"] / event["queryStringParameters"] /
        event["pathParameters"] / event["cookies"]."""
        src = self._function_source("erasure_handler")
        violations = self._scan_for_unsafe_tenant_id_sources(src)
        assert not violations, (
            f"TenantId-provenance violation in erasure_handler: {violations}"
        )

    def test_extract_tenant_id_helper_reads_authorizer_only(self):
        """_extract_tenant_id_from_authorizer's body MUST reference
        ONLY event["requestContext"]["authorizer"][...]."""
        src = self._function_source("_extract_tenant_id_from_authorizer")
        tree = ast.parse(src)
        # Every event[...] subscript chain in the function must start
        # with event["requestContext"]
        for sub in ast.walk(tree):
            if not self._is_event_subscript(sub):
                continue
            key = self._subscript_first_key(sub)
            assert key == "requestContext", (
                f"_extract_tenant_id_from_authorizer reads event[{key!r}] "
                f"— only event['requestContext'] is permitted"
            )

    @patch("contract_agent.handler.handle_message",
           return_value=("response", [], _DEFAULT_METADATA))
    @patch("contract_agent.handler.ContractSource")
    @patch("contract_agent.handler.get_store")
    @patch("contract_agent.handler.RUNTIME", "lambda")
    def test_body_tenant_id_does_not_reach_lock_acquire(
        self, mock_store_factory, mock_cs, mock_handle, monkeypatch,
    ):
        """Behavioral test: if request body carries a tenant_id, the
        PHASE 1 lock check MUST be called with the authorizer's
        tenant_id, NOT the body's. Contract: T135 + DEC-026 spirit."""
        mock_store = MagicMock()
        mock_store.load_session.return_value = []
        mock_store.get_tenant_config.return_value = None
        mock_store_factory.return_value = mock_store

        stub_lock = MagicMock()
        stub_lock.check.return_value = None  # free
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        # body has tenant_id=evil-tenant; authorizer has tenant_id=alpha
        evt = _make_event(
            tenant_id="real-alpha", body_tenant_id="evil-tenant"
        )
        result = _handler_mod.lambda_handler(evt, None)
        assert result["statusCode"] == 200

        # PHASE 1 check should have been called with "real-alpha" only
        # (and PHASE 3 also). Never "evil-tenant".
        for call in stub_lock.check.call_args_list:
            args = call.args or call.kwargs
            # Both positional and kw forms acceptable
            if call.args:
                assert call.args[0] == "real-alpha"
            else:
                assert call.kwargs.get("tenant_id") == "real-alpha"


# =============================================================
# P01 retry-config attachment (T133 Pass-1 perf finding closure)
# =============================================================


class TestP01RetryConfig:
    """The lazy boto3.resource() construction in UploadLock.__init__
    MUST attach a bounded-retry / explicit-timeout Config so the SDK
    default (5 retries, no explicit timeout) cannot blow API Gateway's
    30s integration cap on the Erasure path or inflate Query latency
    under partial throttling.

    Verified by introspecting the module-level constant directly AND by
    monkeypatching boto3.resource to capture the config kwarg passed at
    construction time."""

    def test_module_constant_is_bounded(self):
        """_UPLOAD_LOCK_CLIENT_CONFIG exists with the expected values."""
        from contract_agent.upload_lock import _UPLOAD_LOCK_CLIENT_CONFIG

        # Config introspection: botocore.config.Config exposes the
        # retries dict and timeouts as attributes.
        assert _UPLOAD_LOCK_CLIENT_CONFIG.retries["max_attempts"] == 2
        assert _UPLOAD_LOCK_CLIENT_CONFIG.retries["mode"] == "standard"
        assert _UPLOAD_LOCK_CLIENT_CONFIG.connect_timeout == 2
        assert _UPLOAD_LOCK_CLIENT_CONFIG.read_timeout == 2

    def test_lazy_resource_passes_config(self, monkeypatch):
        """UploadLock(None) → calls boto3.resource with config=
        _UPLOAD_LOCK_CLIENT_CONFIG. Mocks boto3.resource to capture the
        kwargs without actually building a client."""
        import contract_agent.upload_lock as upload_lock_mod

        captured = {}
        fake_resource = MagicMock()

        def fake_boto3_resource(service, **kwargs):
            captured["service"] = service
            captured["kwargs"] = kwargs
            return fake_resource

        monkeypatch.setattr(
            "boto3.resource", fake_boto3_resource
        )

        # Construct an UploadLock without passing dynamodb_resource —
        # this exercises the lazy-construction branch.
        instance = upload_lock_mod.UploadLock(
            "governium-test-tenant-locks"
        )
        assert instance is not None
        assert captured["service"] == "dynamodb"
        # Region pin (DEC-037)
        assert captured["kwargs"]["region_name"] == "eu-central-1"
        # P01 — bounded config attached
        cfg = captured["kwargs"]["config"]
        assert cfg is upload_lock_mod._UPLOAD_LOCK_CLIENT_CONFIG
        # And the values are what we expect
        assert cfg.retries["max_attempts"] == 2
        assert cfg.connect_timeout == 2
        assert cfg.read_timeout == 2

    def test_existing_singleton_mismatch_test_still_works(self):
        """Sanity: the P01 config attachment must NOT break the
        get_upload_lock singleton mismatch check (which raises
        ValueError on table_name drift across calls). If P01 broke
        Config equality across instances, the existing test would have
        regressed; this test pins that compatibility."""
        from contract_agent.upload_lock import (
            get_upload_lock,
            _reset_upload_lock_singleton,
        )
        from moto import mock_aws
        import boto3 as _boto3

        # The dedicated fixture lives in test_upload_lock.py; we
        # replicate the minimal setup here to keep this test
        # self-contained (and to avoid cross-file fixture coupling).
        with mock_aws():
            resource = _boto3.resource(
                "dynamodb", region_name="eu-central-1"
            )
            resource.create_table(
                TableName="governium-test-tenant-locks",
                KeySchema=[
                    {"AttributeName": "tenant_id", "KeyType": "HASH"},
                ],
                AttributeDefinitions=[
                    {"AttributeName": "tenant_id", "AttributeType": "S"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
            _reset_upload_lock_singleton()
            first = get_upload_lock("governium-test-tenant-locks")
            assert first.table.name == "governium-test-tenant-locks"
            with pytest.raises(ValueError):
                get_upload_lock("governium-test-different-locks")
            _reset_upload_lock_singleton()
