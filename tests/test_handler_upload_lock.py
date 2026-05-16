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
        # T04 (Pass-1 P1 test-quality): pin the TTL value. Erasure's
        # happy-path test asserts ``MAX_DURATION_S_ERASURE``; Ingestion's
        # equivalent must mirror it. A regression that swapped Ingestion's
        # 900s for Erasure's 300s — or that hardcoded a literal — would
        # produce subtle TTL misbehavior (premature stale-takeover) that
        # other tests would miss. Design § 4.9 mandates Ingestion = 900s.
        from contract_agent.upload_lock import MAX_DURATION_S_INGESTION
        assert call_kwargs["max_duration_s"] == MAX_DURATION_S_INGESTION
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
        # T02 (Pass-1 P1 test-quality): tightened from
        # ``in (200, 500)`` → ``== 500``. Under the simulated
        # ``_get_chromadb_client`` raising, ALL stores are empty
        # (pii / dynamo mocks return empty; chroma client failed). The
        # 500-or-empty branch at handler.py:1178 is the deterministic
        # outcome here — accepting 200 would mean a future regression
        # that returned 200 on partial failure would not flip this test.
        # The load-bearing assertion for THIS test remains that the
        # lock was released regardless of exit-status — the finally
        # block ran.
        assert result["statusCode"] == 500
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

    # Surfaces whose first-key values are caller-controlled (NOT
    # acceptable as tenant_id provenance for query / erasure handlers):
    # body, queryStringParameters, multiValueQueryStringParameters,
    # pathParameters, cookies, multiValueHeaders, headers — REST API v1
    # surfaces. rawPath / rawQueryString / stageVariables — HTTP API v2
    # surfaces (S02 P2 security expansion; HTTP API v2's stageVariables
    # is operator-set at deploy time so technically not caller-controlled,
    # but flagging here as belt-and-braces because (a) we do not deploy
    # HTTP API v2 today, (b) any future stage-var-based tenant_id would
    # bypass the REQUEST authorizer's defense per S20 9e690fd).
    _CALLER_CONTROLLED_KEYS = frozenset({
        "body", "queryStringParameters", "multiValueQueryStringParameters",
        "pathParameters", "cookies", "multiValueHeaders", "headers",
        # S02 — HTTP API v2 surfaces:
        "rawPath", "rawQueryString", "stageVariables",
    })

    # S02 — caller-controlled SECOND-level keys nested inside
    # event["requestContext"][...]. The Cognito REQUEST authorizer pattern
    # is event["requestContext"]["authorizer"]["tenant_id"]; HTTP API v2
    # native headers surface as event["requestContext"]["http"]["headers"]
    # — same root, but the inner path is caller-controlled. The walker
    # rejects "http" / "headers" sub-paths under requestContext while
    # allowing "authorizer" through.
    _CALLER_CONTROLLED_REQUEST_CONTEXT_SUBKEYS = frozenset({
        "http", "headers",
    })

    def _is_event_subscript(self, node):
        """Return True if `node` is ``event[...]`` (event is a Name)."""
        return (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == "event"
        )

    def _is_subscript_chain_rooted_at(self, node, root_name: str):
        """Return True if a Subscript chain bottoms out at a Name node
        whose id equals `root_name`. Walks through nested .value
        Subscripts. Used to detect aliased forms like
        ``e["body"]["tenant_id"]`` where `e` is bound earlier in scope."""
        cur = node
        while isinstance(cur, ast.Subscript):
            cur = cur.value
        return isinstance(cur, ast.Name) and cur.id == root_name

    def _subscript_key_chain(self, node) -> tuple:
        """For a chained subscript like ``event["A"]["B"]["C"]``, return
        the tuple of literal string keys in order: ``("A", "B", "C")``.
        Non-constant keys are returned as None. The bottom Name is
        returned as the FIRST element of the chain (so caller can
        distinguish ``event[...]`` from ``other_var[...]``).

        S02 — replaces the old _subscript_first_key + nested walk that
        only saw the outermost subscript and missed deep chains like
        event["requestContext"]["http"]["headers"]["x-tenant"]."""
        keys = []
        cur = node
        while isinstance(cur, ast.Subscript):
            slc = cur.slice
            if isinstance(slc, ast.Constant) and isinstance(slc.value, str):
                keys.append(slc.value)
            else:
                keys.append(None)
            cur = cur.value
        # cur is now the root (Name or Call or whatever).
        keys.reverse()  # outermost-first → innermost-last
        # Reverse again: we want innermost (root-key) FIRST, outermost LAST.
        # Wait — walking via .value goes outer-to-inner, then keys.reverse
        # flips to inner-to-outer. Result: ("A", "B", "C") means
        # event["A"]["B"]["C"]. That's what callers want.
        if isinstance(cur, ast.Name):
            return tuple(keys)
        # Unknown root (Call, Attribute, etc.) — return empty.
        return tuple()

    def _is_caller_controlled_chain(self, keys: tuple) -> tuple:
        """Given a key chain tuple from _subscript_key_chain, return
        a (is_unsafe: bool, reason: str) pair.

        Unsafe conditions:
          - First key in _CALLER_CONTROLLED_KEYS (REST v1 + HTTP v2).
          - First key == "requestContext" AND second key in
            _CALLER_CONTROLLED_REQUEST_CONTEXT_SUBKEYS (HTTP API v2
            native headers / requestContext.http.headers).
        """
        if not keys:
            return False, ""
        if keys[0] in self._CALLER_CONTROLLED_KEYS:
            return True, f"event[{keys[0]!r}]"
        if (keys[0] == "requestContext"
                and len(keys) > 1
                and keys[1] in self._CALLER_CONTROLLED_REQUEST_CONTEXT_SUBKEYS):
            return (
                True,
                f"event['requestContext'][{keys[1]!r}] (HTTP API v2 surface)",
            )
        return False, ""

    def _function_source(self, func_name: str) -> str:
        """Extract the source text of a top-level function in handler.py."""
        source = inspect.getsource(_handler_mod)
        module = ast.parse(source)
        for node in module.body:
            if isinstance(node, ast.FunctionDef) and node.name == func_name:
                return ast.get_source_segment(source, node)
        raise AssertionError(f"function {func_name!r} not found in handler.py")

    def _build_event_alias_map(self, tree):
        """Pass-1 data-flow: build a map of local-var-name → originating
        event subscript-key chain. Captures the bypass patterns the
        Pass-1 audit traced:
          (a) intermediate var hop: ``body = event["body"]``
          (b) aliased event: ``e = event``
          (c) .get() form: ``b = event.get("body", {})``
          (d) walrus: ``(b := event["body"])`` — handled in Pass 2

        Return: ``dict[str, tuple]`` where the tuple is the chain of
        string keys from event[...] (or an alias's chain extended by
        further subscripts). Empty tuple means "alias for bare event".
        Non-trackable assignments (non-Name target, dynamic key, etc.)
        are not added — the walker stays conservative."""
        alias_map = {}

        for node in ast.walk(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            # Collect single-target Name assignments only (Pass-1 keeps
            # the data-flow simple; tuple unpacking is handled separately
            # below as best-effort).
            targets = []
            if isinstance(node, ast.Assign):
                # Skip multi-target / star / tuple-unpack assigns here —
                # handle in pass 2 as conservative-flag.
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        targets.append(tgt.id)
            else:  # AnnAssign
                if isinstance(node.target, ast.Name):
                    targets.append(node.target.id)

            if not targets or node.value is None:
                continue

            rhs = node.value

            # Case (b): aliased event — ``e = event``.
            if isinstance(rhs, ast.Name) and rhs.id == "event":
                for t in targets:
                    alias_map[t] = ()  # bare event alias
                continue

            # Case (a): direct subscript chain from event — ``body = event["body"]``.
            if isinstance(rhs, ast.Subscript):
                keys = self._subscript_key_chain(rhs)
                if keys:
                    for t in targets:
                        alias_map[t] = keys
                    continue
                # Subscript chain rooted at an alias?
                # e.g. ``body = e["body"]`` where e was aliased to event.
                cur = rhs
                inner_keys = []
                while isinstance(cur, ast.Subscript):
                    slc = cur.slice
                    if isinstance(slc, ast.Constant) and isinstance(slc.value, str):
                        inner_keys.append(slc.value)
                    else:
                        inner_keys.append(None)
                    cur = cur.value
                if isinstance(cur, ast.Name) and cur.id in alias_map:
                    inner_keys.reverse()
                    # The alias's chain is the prefix; this subscript chain extends it.
                    combined = alias_map[cur.id] + tuple(inner_keys)
                    for t in targets:
                        alias_map[t] = combined
                    continue

            # Case (c): ``b = event.get("body", ...)`` — model as if it were event["body"].
            if (isinstance(rhs, ast.Call)
                    and isinstance(rhs.func, ast.Attribute)
                    and rhs.func.attr == "get"
                    and isinstance(rhs.func.value, ast.Name)
                    and rhs.func.value.id == "event"
                    and rhs.args
                    and isinstance(rhs.args[0], ast.Constant)
                    and isinstance(rhs.args[0].value, str)):
                for t in targets:
                    alias_map[t] = (rhs.args[0].value,)
                continue

            # Case (c'): chained .get() — ``event.get("body", {}).get("tenant_id")``.
            # Walk the Attribute chain.
            if (isinstance(rhs, ast.Call)
                    and isinstance(rhs.func, ast.Attribute)
                    and rhs.func.attr == "get"
                    and rhs.args
                    and isinstance(rhs.args[0], ast.Constant)
                    and isinstance(rhs.args[0].value, str)):
                # Walk inner: rhs.func.value should be another Call to .get() OR an event alias
                cur = rhs.func.value
                inner_keys = [rhs.args[0].value]
                while (isinstance(cur, ast.Call)
                       and isinstance(cur.func, ast.Attribute)
                       and cur.func.attr == "get"
                       and cur.args
                       and isinstance(cur.args[0], ast.Constant)
                       and isinstance(cur.args[0].value, str)):
                    inner_keys.append(cur.args[0].value)
                    cur = cur.func.value
                # cur should now be the root: Name (event or alias).
                if isinstance(cur, ast.Name):
                    inner_keys.reverse()
                    if cur.id == "event":
                        for t in targets:
                            alias_map[t] = tuple(inner_keys)
                    elif cur.id in alias_map:
                        for t in targets:
                            alias_map[t] = alias_map[cur.id] + tuple(inner_keys)
                    continue

        return alias_map

    def _resolve_rhs_to_event_chain(self, rhs, alias_map):
        """Pass-2 resolver: given an RHS expression and the alias_map,
        try to derive the originating event subscript-key chain. Returns
        a tuple of keys (or empty tuple if not derivable / not from
        event). Handles Subscript chains rooted at event or any alias.
        Handles .get() rooted at event or any alias."""
        # Direct Subscript chain on event or an alias.
        if isinstance(rhs, ast.Subscript):
            keys = []
            cur = rhs
            while isinstance(cur, ast.Subscript):
                slc = cur.slice
                if isinstance(slc, ast.Constant) and isinstance(slc.value, str):
                    keys.append(slc.value)
                else:
                    keys.append(None)
                cur = cur.value
            keys.reverse()
            if isinstance(cur, ast.Name):
                if cur.id == "event":
                    return tuple(keys)
                if cur.id in alias_map:
                    return alias_map[cur.id] + tuple(keys)

        # .get() chain rooted at event or an alias.
        if (isinstance(rhs, ast.Call)
                and isinstance(rhs.func, ast.Attribute)
                and rhs.func.attr == "get"
                and rhs.args
                and isinstance(rhs.args[0], ast.Constant)
                and isinstance(rhs.args[0].value, str)):
            cur = rhs.func.value
            inner_keys = [rhs.args[0].value]
            while (isinstance(cur, ast.Call)
                   and isinstance(cur.func, ast.Attribute)
                   and cur.func.attr == "get"
                   and cur.args
                   and isinstance(cur.args[0], ast.Constant)
                   and isinstance(cur.args[0].value, str)):
                inner_keys.append(cur.args[0].value)
                cur = cur.func.value
            inner_keys.reverse()
            if isinstance(cur, ast.Name):
                if cur.id == "event":
                    return tuple(inner_keys)
                if cur.id in alias_map:
                    return alias_map[cur.id] + tuple(inner_keys)

        # Bare Name reference to an alias-tracked variable.
        if isinstance(rhs, ast.Name) and rhs.id in alias_map:
            return alias_map[rhs.id]

        return ()

    def _scan_for_unsafe_tenant_id_sources(self, func_source: str):
        """Walk the function AST. Look for assignments / walrus
        expressions / tuple unpacks that bind a name containing
        'tenant_id' (or an Attribute target like ``self.tenant_id``)
        whose right-hand side ORIGINATES from a caller-controlled
        event surface — including via intermediate-var alias hops,
        bare ``event`` aliases, ``.get()`` forms, and HTTP API v2
        sub-paths like ``event["requestContext"]["http"]["headers"]``.

        S02 (Pass-1 P2 security) — strengthened from the original
        walker that only caught direct ``event["body"]["tenant_id"]``-
        style subscripts. Now catches the eight documented bypass
        patterns enumerated in the Pass-1 audit:

          (a) intermediate var hop: ``body = event["body"]; tenant_id = body["tenant_id"]``
          (b) aliased event: ``e = event; tenant_id = e["body"]["tenant_id"]``
          (c) .get() form: ``event.get("body", {}).get("tenant_id")``
          (d) walrus: ``if (tenant_id := event["body"]["tenant_id"]): ...``
          (e) Attribute targets: ``self.tenant_id = event["body"]["tenant_id"]``
          (f) HTTP API v2 surfaces: rawPath, rawQueryString, stageVariables
          (g) requestContext.http.headers (HTTP API v2 native headers)
          (h) tuple unpacking: ``tenant_id, _ = event["body"]["tenant_id"], None``

        Returns a list of human-readable violation strings — empty
        if the function is clean.
        """
        tree = ast.parse(func_source)
        violations = []

        # Pass 1: data-flow for alias / intermediate-var tracking.
        alias_map = self._build_event_alias_map(tree)

        def _target_contains_tenant_id(tgt):
            """Return True if the target node is a Name or Attribute
            whose final-segment name contains 'tenant_id'. Handles
            ``tenant_id`` (Name), ``self.tenant_id`` (Attribute), and
            unpacks via Tuple/List recursion."""
            if isinstance(tgt, ast.Name):
                return "tenant_id" in tgt.id
            if isinstance(tgt, ast.Attribute):
                return "tenant_id" in tgt.attr
            if isinstance(tgt, (ast.Tuple, ast.List)):
                return any(_target_contains_tenant_id(elt) for elt in tgt.elts)
            return False

        def _check_assignment(node_lineno, target, rhs):
            """Common check for an assignment-like binding. If the
            target name contains 'tenant_id' and the RHS resolves to a
            caller-controlled event chain, emit a violation."""
            if not _target_contains_tenant_id(target):
                return
            if rhs is None:
                return
            # First try direct subscript walk for the simple case
            # (preserves the original walker's behavior for the safe
            # path event["requestContext"]["authorizer"]["tenant_id"]).
            chain = self._resolve_rhs_to_event_chain(rhs, alias_map)
            if chain:
                unsafe, reason = self._is_caller_controlled_chain(chain)
                if unsafe:
                    violations.append(
                        f"line {node_lineno}: tenant_id assigned from "
                        f"{reason} — caller-controlled surface"
                    )
                    return
            # Tuple-RHS form: ``tenant_id, _ = (event["body"]["tenant_id"], None)``
            # The target is a Tuple/List; the RHS may be a Tuple. Best-
            # effort match by position.
            if (isinstance(target, (ast.Tuple, ast.List))
                    and isinstance(rhs, (ast.Tuple, ast.List))):
                for tgt_elt, val_elt in zip(target.elts, rhs.elts):
                    if _target_contains_tenant_id(tgt_elt):
                        sub_chain = self._resolve_rhs_to_event_chain(
                            val_elt, alias_map
                        )
                        if sub_chain:
                            unsafe, reason = self._is_caller_controlled_chain(
                                sub_chain
                            )
                            if unsafe:
                                violations.append(
                                    f"line {node_lineno}: tenant_id "
                                    f"tuple-unpack from {reason} — "
                                    f"caller-controlled surface"
                                )
            # Conservative fallback: ANY subscript inside the RHS that
            # references a caller-controlled surface is flagged. Catches
            # patterns like ``tenant_id = transform(event["body"]["x"])``
            # that the chain-resolver alone won't catch.
            for sub in ast.walk(rhs):
                if not self._is_event_subscript(sub):
                    continue
                # Walk this subscript to get its full chain.
                full_keys = []
                cur = sub
                while isinstance(cur, ast.Subscript):
                    slc = cur.slice
                    if isinstance(slc, ast.Constant) and isinstance(slc.value, str):
                        full_keys.append(slc.value)
                    else:
                        full_keys.append(None)
                    cur = cur.value
                full_keys.reverse()
                unsafe, reason = self._is_caller_controlled_chain(tuple(full_keys))
                if unsafe:
                    violations.append(
                        f"line {node_lineno}: tenant_id RHS references "
                        f"{reason} — caller-controlled surface"
                    )

        # Pass 2: walk for tenant_id assignments / walrus / unpacks.
        for node in ast.walk(tree):
            # Assign — ``tenant_id = ...``, ``self.tenant_id = ...``,
            # ``tenant_id, x = (...)``.
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    _check_assignment(node.lineno, tgt, node.value)
                continue
            # AnnAssign — ``tenant_id: str = ...``.
            if isinstance(node, ast.AnnAssign):
                _check_assignment(node.lineno, node.target, node.value)
                continue
            # Walrus (NamedExpr) — ``(tenant_id := event["body"]["tenant_id"])``.
            if isinstance(node, ast.NamedExpr):
                _check_assignment(node.lineno, node.target, node.value)
                continue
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
            keys = self._subscript_key_chain(sub)
            first = keys[0] if keys else None
            assert first == "requestContext", (
                f"_extract_tenant_id_from_authorizer reads event[{first!r}] "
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

        # T03 (Pass-1 P1 test-quality): pin the call_count BEFORE the
        # loop so a regression that short-circuits BEFORE PHASE 1 or
        # PHASE 3 (e.g. an exception path that returns 503 early) does
        # not silently make the loop vacuous (an empty iterator passes
        # any per-element assertion). PHASE 1 + PHASE 3 = 2 check calls
        # on the happy path.
        assert stub_lock.check.call_count == 2, (
            f"PHASE 1 + PHASE 3 should have invoked check() twice; got "
            f"call_count={stub_lock.check.call_count}"
        )

        # PHASE 1 check should have been called with "real-alpha" only
        # (and PHASE 3 also). Never "evil-tenant".
        for call in stub_lock.check.call_args_list:
            # T03: drop the dead local `args = call.args or call.kwargs`
            # — the variable was never used. Both positional and kw
            # forms are acceptable in the assertion.
            if call.args:
                assert call.args[0] == "real-alpha"
            else:
                assert call.kwargs.get("tenant_id") == "real-alpha"

    # =============================================================
    # T01 (Pass-1 P0 test-quality) — planted-offender negative tests
    # =============================================================
    #
    # The original walker only tested positive cases against the
    # CURRENT clean handler code. If a future regression weakens the
    # walker (catches none of the bypass patterns), no test catches
    # the silent failure. These negative tests pin both directions:
    #   - planted offender (synthetic unsafe source) → walker MUST flag
    #   - safe pattern (current handler form) → walker MUST NOT flag
    # Each of the eight bypass patterns documented in the Pass-1 audit
    # gets a parametrized positive + negative case here.

    # Format: (label, unsafe_source, expected_at_least_n_violations)
    # The walker may flag more than one violation per source (e.g. via
    # the conservative-fallback walk on top of the chain-resolver) —
    # so we assert "at least N" rather than exact equality.
    _PLANTED_OFFENDERS = [
        (
            "direct subscript on body",
            """
def planted_a():
    tenant_id = event["body"]["tenant_id"]
    return tenant_id
""",
            1,
        ),
        (
            "intermediate var hop on body",
            """
def planted_b():
    body = event["body"]
    tenant_id = body["tenant_id"]
    return tenant_id
""",
            1,
        ),
        (
            "aliased event then subscript",
            """
def planted_c():
    e = event
    tenant_id = e["body"]["tenant_id"]
    return tenant_id
""",
            1,
        ),
        (
            "dot-get form rooted at event",
            """
def planted_d():
    tenant_id = event.get("body", {}).get("tenant_id")
    return tenant_id
""",
            1,
        ),
        (
            "walrus operator binding",
            """
def planted_e():
    if (tenant_id := event["body"]["tenant_id"]):
        return tenant_id
    return None
""",
            1,
        ),
        (
            "attribute target self.tenant_id",
            """
class Planted:
    def f(self, event):
        self.tenant_id = event["body"]["tenant_id"]
        return self.tenant_id
""",
            1,
        ),
        (
            "tuple unpack",
            """
def planted_g():
    tenant_id, other = event["body"]["tenant_id"], None
    return tenant_id
""",
            1,
        ),
        (
            "HTTP API v2 native headers via requestContext.http.headers",
            """
def planted_h():
    tenant_id = event["requestContext"]["http"]["headers"]["x-tenant"]
    return tenant_id
""",
            1,
        ),
        (
            "HTTP API v2 stageVariables",
            """
def planted_i():
    tenant_id = event["stageVariables"]["tenant_id"]
    return tenant_id
""",
            1,
        ),
        (
            "rawPath surface",
            """
def planted_j():
    tenant_id = event["rawPath"].split("/")[1]
    return tenant_id
""",
            1,
        ),
        (
            "pathParameters",
            """
def planted_k():
    tenant_id = event["pathParameters"]["tenant_id"]
    return tenant_id
""",
            1,
        ),
        (
            "queryStringParameters",
            """
def planted_l():
    tenant_id = event["queryStringParameters"]["t"]
    return tenant_id
""",
            1,
        ),
        (
            "cookies",
            """
def planted_m():
    tenant_id = event["cookies"]["tenant"]
    return tenant_id
""",
            1,
        ),
        (
            "headers",
            """
def planted_n():
    tenant_id = event["headers"]["x-tenant"]
    return tenant_id
""",
            1,
        ),
    ]

    @pytest.mark.parametrize(
        "label,unsafe_source,min_violations",
        _PLANTED_OFFENDERS,
        ids=[p[0] for p in _PLANTED_OFFENDERS],
    )
    def test_walker_flags_planted_offenders(
        self, label, unsafe_source, min_violations,
    ):
        """Negative-coverage: feed each documented bypass pattern through
        the walker and assert it flags AT LEAST one violation. A
        regression that silently neuters the walker (returns empty for
        unsafe code) would fail here. Mirrors the DEC-026 standalone-
        invariant negative-test pattern.
        """
        violations = self._scan_for_unsafe_tenant_id_sources(unsafe_source)
        assert len(violations) >= min_violations, (
            f"Walker FAILED to flag planted offender [{label}]:\n"
            f"  source: {unsafe_source.strip()}\n"
            f"  violations returned: {violations}"
        )

    # Format: (label, safe_source) — these patterns MUST NOT be flagged.
    _SAFE_PATTERNS = [
        (
            "direct authorizer extraction",
            """
def safe_a():
    authorizer = event["requestContext"]["authorizer"]
    tenant_id = authorizer["tenant_id"]
    return tenant_id
""",
        ),
        (
            "deep subscript through requestContext->authorizer",
            """
def safe_b():
    tenant_id = event["requestContext"]["authorizer"]["tenant_id"]
    return tenant_id
""",
        ),
        (
            "helper-call result (not from event directly)",
            """
def safe_c():
    tenant_id = _extract_tenant_id_from_authorizer(event)
    return tenant_id
""",
        ),
        (
            "no tenant_id assignment in function",
            """
def safe_d():
    body = event["body"]
    message = body["message"]
    return message
""",
        ),
        (
            "authorizer subscript via intermediate var",
            """
def safe_e():
    authorizer = event["requestContext"]["authorizer"]
    tenant_id = authorizer["tenant_id"]
    role = authorizer["role"]
    return tenant_id, role
""",
        ),
    ]

    @pytest.mark.parametrize(
        "label,safe_source",
        _SAFE_PATTERNS,
        ids=[p[0] for p in _SAFE_PATTERNS],
    )
    def test_walker_does_not_flag_safe_patterns(self, label, safe_source):
        """Positive-control: the walker must NOT false-positive on safe
        patterns currently used (or that could be used) in handler.py.
        If this test fails, the walker has a false-positive bug — fix
        the walker, do NOT weaken the safe pattern.
        """
        violations = self._scan_for_unsafe_tenant_id_sources(safe_source)
        assert not violations, (
            f"Walker FALSE-POSITIVED on safe pattern [{label}]:\n"
            f"  source: {safe_source.strip()}\n"
            f"  violations returned: {violations}"
        )


# =============================================================
# T05 (Pass-1 P1) — pin _INGESTION_LOCK_RETRY_SLEEPS_S schedule values
# =============================================================


class TestIngestionRetrySchedule:
    """The (5, 15, 45) backoff schedule is design-§ 4.6 explicit. Tests
    elsewhere pin the LOOP ITERATIONS (4 attempts) by monkeypatching
    the tuple to (0, 0, 0). Without an independent assertion on the
    actual tuple values, a regression to (1, 1, 1) — same length, but
    65× faster contention turnaround than the design intends — would
    pass every other test in the suite.
    """

    def test_retry_schedule_matches_design(self):
        """The module-level retry-sleep tuple MUST be (5, 15, 45) per
        design § 4.6. Three elements (because 4 attempts → 3 sleeps
        between them); values geometric base-3 (5s, 15s, 45s) = 65s
        total wait."""
        from contract_agent.handler import _INGESTION_LOCK_RETRY_SLEEPS_S
        assert _INGESTION_LOCK_RETRY_SLEEPS_S == (5, 15, 45), (
            f"design § 4.6 mandates (5, 15, 45); got "
            f"{_INGESTION_LOCK_RETRY_SLEEPS_S!r}"
        )


# =============================================================
# F01 (Pass-1 P0 correctness) — Ingestion ClientError propagation
# =============================================================


# ClientError taxonomy that should propagate out of the handler so SQS
# event-source-mapping redelivers. This subsumes T08's parametrize
# request — same six codes the security/test-quality lenses called out.
_INGESTION_CLIENT_ERROR_CODES = [
    "ThrottlingException",
    "AccessDeniedException",
    "ProvisionedThroughputExceededException",
    "ResourceNotFoundException",
    "ValidationException",
    "InternalServerError",
]


class TestIngestionClientErrorPropagation:
    """F01 (Pass-1 P0 correctness): a DynamoDB ClientError raised by
    upload_lock.acquire() inside _acquire_with_backoff MUST propagate
    out of ingestion_handler — NOT be swallowed by the outer
    ``except Exception`` and returned as ``{"statusCode": 500}``.

    SQS-Lambda event-source-mapping interprets ANY returned status
    code (including 500) as SUCCESSFUL invocation — the message is
    DELETED, never redelivered. A transient DynamoDB outage during
    acquire would SILENTLY DROP the customer's upload. The fix is
    to add an ``except botocore.exceptions.ClientError: raise``
    before the generic ``except Exception``. SQS sees the raised
    exception → message becomes visible again per visibility_timeout
    → redelivery → next time DynamoDB is healthy, success.

    Subsumes T08: parametrized over six ClientError codes (Throttling,
    AccessDenied, ProvisionedThroughputExceeded, ResourceNotFound,
    Validation, InternalServerError) — the same taxonomy the security
    + test-quality lenses asked for.
    """

    @pytest.mark.parametrize("error_code", _INGESTION_CLIENT_ERROR_CODES)
    @patch("contract_agent.handler._s3_client")
    def test_client_error_during_acquire_propagates_for_sqs_redelivery(
        self, mock_s3, error_code, monkeypatch,
    ):
        """``acquire()`` raises ClientError → exception propagates out
        of ``ingestion_handler``. Asserts via ``pytest.raises``. The
        finally block must NOT call release() — we never acquired.
        """
        # Make backoff sleeps instant so test runtime stays low — the
        # error is raised on the first acquire call.
        monkeypatch.setattr(
            "contract_agent.handler._INGESTION_LOCK_RETRY_SLEEPS_S",
            (0, 0, 0),
        )

        stub_lock = MagicMock()
        stub_lock.acquire.side_effect = _client_error(error_code)
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        ctx = _FakeContext(request_id=f"req-ce-{error_code}")
        with pytest.raises(botocore.exceptions.ClientError) as exc_info:
            _handler_mod.ingestion_handler(_make_sqs_event(), ctx)
        assert exc_info.value.response["Error"]["Code"] == error_code
        # Lock was NEVER acquired (the first acquire() raised). The
        # finally block sees lock_acquired=False and skips release.
        stub_lock.release.assert_not_called()


# =============================================================
# T06 (Pass-1 P1 test-quality) — release-failure does not shadow primary
# =============================================================


class TestReleaseFailureDoesNotShadowPrimary:
    """The handler's finally block wraps release() in try/except. If a
    refactor removes that wrapper, a release-time ClientError would
    SHADOW whatever raised inside the try (the customer would see a
    DynamoDB error instead of the actual processing failure / response).

    These tests pin the contract: whether the primary outcome is an
    exception (Ingestion) or a 500 (Erasure mid-flight), a release
    failure during cleanup must be logged but never raised / never
    rewrite the response.
    """

    @patch("contract_agent.handler.scan_for_malware", return_value=_MockScanOK)
    @patch("contract_agent.handler.validate_upload", return_value=_MockValidationOK)
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler.ingest_file",
           side_effect=RuntimeError("primary processing failure"))
    @patch("contract_agent.handler._s3_client")
    def test_ingestion_release_failure_does_not_shadow_primary(
        self, mock_s3, mock_ingest, mock_get_dynamo_store,
        mock_pii_cls, mock_validate, mock_scan, monkeypatch,
    ):
        """Ingestion: ingest_file raises RuntimeError → outer ``except
        Exception`` returns 500 → finally release() raises ClientError →
        the ClientError is LOGGED but does NOT propagate out (response
        stays as the 500 from the primary). Without the try/except
        around release(), the release ClientError would override the
        finally-block exit and propagate out (which SQS would interpret
        as failure and redeliver — wrong for a non-transient processing
        error)."""
        mock_s3.head_object.return_value = _mock_s3_head_metadata()

        stub_lock = MagicMock()
        stub_lock.acquire.return_value = True
        stub_lock.release.side_effect = _client_error("ThrottlingException")
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        ctx = _FakeContext(request_id="req-shadow-ingest")
        # The primary outcome: 500 from the generic Exception handler.
        # The release failure must NOT rewrite that to a raised exception.
        result = _handler_mod.ingestion_handler(_make_sqs_event(), ctx)
        assert result["statusCode"] == 500
        # Release WAS attempted (proving the finally ran).
        stub_lock.release.assert_called_once_with(
            "tenant_abc", "req-shadow-ingest"
        )

    @patch("contract_agent.handler._get_chromadb_client")
    @patch("contract_agent.handler.get_pii_store")
    @patch("contract_agent.handler.get_dynamo_store")
    @patch("contract_agent.handler._s3_client")
    def test_erasure_release_failure_does_not_shadow_primary(
        self, mock_s3, mock_get_dynamo_store, mock_pii_cls,
        mock_chroma, monkeypatch,
    ):
        """Erasure: deletion pipeline succeeds (200) → finally release()
        raises ClientError → the ClientError is LOGGED but does NOT
        propagate out (response stays as 200 from the success path).
        Without the try/except around release(), the release error
        would override the 200 with an unhandled exception."""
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
        stub_lock.release.side_effect = _client_error("ThrottlingException")
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        ctx = _FakeContext(request_id="req-shadow-erase")
        # Primary outcome: 200 success. Release error must not shadow.
        result = _handler_mod.erasure_handler(_make_erasure_event(), ctx)
        assert result["statusCode"] == 200
        stub_lock.release.assert_called_once_with(
            "tenant_abc", "req-shadow-erase"
        )


# =============================================================
# T07 (Pass-1 P1 test-quality) — pin PHASE 1 → PHASE 3 ordering
# =============================================================


class TestQueryPhaseOrderingPin:
    """T07 (Pass-1 P1 test-quality): the existing happy-path test asserts
    ``check.call_count == 2`` but does NOT pin WHICH check came first.
    A regression that flipped PHASE 1 / PHASE 3 ordering — or that
    inserted PHASE 3 before PHASE 2's ContractSource construction —
    would not be caught.

    This test uses a per-stage tracker list to pin the explicit order:
    PHASE-1 check → ContractSource construction → PHASE-3 check →
    handle_message.
    """

    @patch("contract_agent.handler.handle_message")
    @patch("contract_agent.handler.ContractSource")
    @patch("contract_agent.handler.get_store")
    @patch("contract_agent.handler.RUNTIME", "lambda")
    def test_phase1_contract_source_phase3_handle_message_order(
        self, mock_store_factory, mock_cs, mock_handle, monkeypatch,
    ):
        """Pin the design § 4.5 sequencing: PHASE 1 check fires first,
        then PHASE 2 (ContractSource construction opens the SQLite read
        transaction), then PHASE 3 check fires (TOCTOU re-check from
        inside the held shared OS lock), then handle_message runs
        against the data_source. A regression that swaps PHASE 1 /
        PHASE 3 or pushes PHASE 3 before PHASE 2 would change the
        sequence the trackers record.
        """
        seq = []

        mock_store = MagicMock()
        mock_store.load_session.return_value = []
        mock_store.get_tenant_config.return_value = None
        mock_store_factory.return_value = mock_store

        stub_lock = MagicMock()
        stub_lock.check = MagicMock(
            side_effect=lambda *a, **kw: seq.append("check") or None
        )
        monkeypatch.setattr(
            "contract_agent.handler.get_upload_lock", lambda: stub_lock
        )

        sentinel_cs = MagicMock()
        mock_cs.side_effect = (
            lambda *a, **kw: seq.append("contract_source") or sentinel_cs
        )
        mock_handle.side_effect = (
            lambda *a, **kw: (seq.append("handle_message")
                              or ("response", [], _DEFAULT_METADATA))
        )

        result = _handler_mod.lambda_handler(_make_event(), None)
        assert result["statusCode"] == 200
        # Exactly the design § 4.5 ordering:
        #   PHASE 1 lock check → PHASE 2 ContractSource construction →
        #   PHASE 3 lock check → handle_message
        assert seq == [
            "check",            # PHASE 1
            "contract_source",  # PHASE 2
            "check",            # PHASE 3
            "handle_message",   # PHASE 4
        ], f"unexpected phase ordering: {seq}"


# =============================================================
# S01 (Pass-1 P2 security) — _SAFE_ID_RE validation in extractor
# =============================================================


# Inputs the helper MUST reject as a malformed authorizer tenant_id.
# Each is a string that fails _SAFE_ID_RE: whitespace, NULL bytes,
# path-traversal sequences, length > 64, or characters outside
# [a-zA-Z0-9_\-].
_INVALID_TENANT_ID_INPUTS = [
    # label,                        value
    ("leading whitespace",          " alpha"),
    ("trailing whitespace",         "alpha "),
    ("embedded space",              "alpha beta"),
    ("embedded newline",            "alpha\nbeta"),
    ("embedded tab",                "alpha\tbeta"),
    ("NULL byte injection",         "alpha\x00"),
    ("path-traversal dotdot",       "../alpha"),
    ("forward slash",               "alpha/beta"),
    ("backslash",                   "alpha\\beta"),
    ("length 65 (1 over cap)",      "a" * 65),
    ("length 100",                  "a" * 100),
    ("dot character",               "alpha.beta"),
    ("colon character",             "alpha:beta"),
    ("percent encoding",            "alpha%20"),
    ("unicode character",           "alphabетa"),  # mixed Latin+Cyrillic
    ("html injection",              "<script>"),
    ("dollar sign",                 "alpha$beta"),
]


class TestExtractTenantIdRegexValidation:
    """S01 (Pass-1 P2 security): _extract_tenant_id_from_authorizer
    enforces _SAFE_ID_RE (parity with auth.py:49 _SAFE_TENANT_RE) as
    belt-and-braces against authorizer drift. Without this regex,
    a malformed tenant_id from a compromised / buggy authorizer would
    be reflected into the 503 response body AND flow into ChromaDB
    collection-name construction.
    """

    @pytest.mark.parametrize(
        "label,bad_value",
        _INVALID_TENANT_ID_INPUTS,
        ids=[p[0] for p in _INVALID_TENANT_ID_INPUTS],
    )
    def test_extractor_rejects_invalid_tenant_id(self, label, bad_value):
        """Each malformed input raises KeyError from the helper. The
        regex check is the second layer of defense after the
        isinstance + truthy check.
        """
        event = {
            "requestContext": {
                "authorizer": {"tenant_id": bad_value, "role": "viewer"},
            },
            "body": "{}",
        }
        with pytest.raises(KeyError):
            _handler_mod._extract_tenant_id_from_authorizer(event)

    def test_extractor_accepts_valid_tenant_id(self):
        """Sanity: the regex does NOT false-positive on valid
        tenant_ids matching ``^[a-zA-Z0-9_\\-]{1,64}$``.
        """
        for valid in (
            "alpha", "alpha-beta", "alpha_beta", "alpha-beta-123",
            "TENANT_ABC", "a", "a" * 64,
        ):
            event = {
                "requestContext": {
                    "authorizer": {"tenant_id": valid, "role": "viewer"},
                },
                "body": "{}",
            }
            assert _handler_mod._extract_tenant_id_from_authorizer(event) == valid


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
