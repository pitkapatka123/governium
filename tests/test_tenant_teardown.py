"""
Tests for _tenant_teardown (dev-only direct-invoke teardown backdoor) in handler.py.

Unlike the GDPR Art.17 erasure_handler path, _tenant_teardown drops
an entire synthetic test tenant (ChromaDB collections + S3 objects
+ PII mappings + tenant-data rows) in one invocation. It is NOT
wired to any API Gateway route, is direct-invoke-only, and must
abort before any destructive call fires when the Lambda's
ENVIRONMENT is not 'dev' or 'staging'.

Each test that carries a mutation-probe docstring enumerates the
specific mutation its assertions trip. Mutation-probed locally
before commit (apply mutation, test FAIL; revert, test PASS).

Run from claude_architect_lab/:
    pytest -q tests/test_tenant_teardown.py
"""

import json
import secrets
import pytest
from unittest.mock import patch, MagicMock, call

import contract_agent.config as _cfg
import contract_agent.handler as _handler


# ---- HMAC key fixture (same pattern as test_erasure_handler) ----
_TEST_HMAC_KEY = secrets.token_bytes(32)


@pytest.fixture(autouse=True)
def _install_test_hmac_key(monkeypatch):
    monkeypatch.setattr(_cfg, "_cached_audit_hmac_key", None)
    monkeypatch.setattr(_cfg, "get_audit_hmac_key", lambda: _TEST_HMAC_KEY)
    yield
    monkeypatch.setattr(_cfg, "_cached_audit_hmac_key", None)


# ---- Helpers ----

def _make_teardown_event(tenant_id="smoketest", action="tenant_teardown"):
    """Build a direct-invoke payload for _tenant_teardown."""
    event = {"action": action}
    if tenant_id is not None:
        event["tenant_id"] = tenant_id
    return event


def _empty_dynamo_mock():
    """Build a MagicMock DynamoStore whose query returns one empty page."""
    mock = MagicMock()
    mock.table.query.return_value = {"Items": [], "LastEvaluatedKey": None}
    return mock


def _empty_pii_mock():
    """Build a MagicMock DynamoPiiStore whose query returns one empty page."""
    mock = MagicMock()
    mock.table.query.return_value = {"Items": [], "LastEvaluatedKey": None}
    return mock


def _empty_s3_mock(s3_patch):
    """Configure the patched _s3_client with an empty list response."""
    s3_patch.list_objects_v2.return_value = {
        "Contents": [],
        "IsTruncated": False,
    }


def _chroma_client_mock(missing=True):
    """Return a ChromaDB client mock.

    If missing=True, every delete_collection raises "does not exist" —
    simulating a tenant with no ChromaDB residue.
    """
    client = MagicMock()
    if missing:
        client.delete_collection.side_effect = Exception(
            "Collection does not exist"
        )
    return client


# =============================================================
# Environment gate — the single highest-risk guard
# =============================================================


class TestTeardownEnvironmentGate:
    """The env gate must refuse everything outside dev/staging
    BEFORE any destructive call fires."""

    def test_prod_returns_403_and_does_not_touch_any_store(self, monkeypatch):
        """
        Mutation probe: if the env gate is removed, this test fails
        on TWO counts: statusCode is 200 instead of 403, AND the
        chromadb / s3 / pii / dynamo mocks receive destructive calls.

        This is the load-bearing defense; prod must NEVER be able
        to drop a whole tenant via direct invoke.
        """
        monkeypatch.setattr(_handler, "ENVIRONMENT", "prod")

        with patch("contract_agent.handler._get_chromadb_client") as mock_chroma_fac, \
             patch("contract_agent.handler._s3_client") as mock_s3, \
             patch("contract_agent.handler.get_pii_store") as mock_pii_fac, \
             patch("contract_agent.handler.get_dynamo_store") as mock_dynamo_fac:

            result = _handler.erasure_handler(_make_teardown_event(), None)

        assert result["statusCode"] == 403, (
            "prod ENVIRONMENT must return 403 before any destructive "
            "call fires"
        )
        body = json.loads(result["body"])
        assert body["environment"] == "prod"
        assert "dev/staging" in body["error"].lower()
        # Critical: NO destructive factory was called.
        mock_chroma_fac.assert_not_called()
        mock_pii_fac.assert_not_called()
        mock_dynamo_fac.assert_not_called()
        # _s3_client is module-level but must receive no calls.
        mock_s3.list_objects_v2.assert_not_called()
        mock_s3.delete_objects.assert_not_called()

    def test_unknown_env_returns_403(self, monkeypatch):
        """Any ENVIRONMENT other than dev/staging must 403."""
        monkeypatch.setattr(_handler, "ENVIRONMENT", "unknown")
        result = _handler.erasure_handler(_make_teardown_event(), None)
        assert result["statusCode"] == 403
        assert json.loads(result["body"])["environment"] == "unknown"

    def test_staging_env_proceeds(self, monkeypatch):
        """ENVIRONMENT=staging must flow past the env gate."""
        monkeypatch.setattr(_handler, "ENVIRONMENT", "staging")

        with patch("contract_agent.handler._get_chromadb_client") as mock_chroma_fac, \
             patch("contract_agent.handler._s3_client") as mock_s3, \
             patch("contract_agent.handler.get_pii_store") as mock_pii_fac, \
             patch("contract_agent.handler.get_dynamo_store") as mock_dynamo_fac:
            mock_chroma_fac.return_value = _chroma_client_mock(missing=True)
            _empty_s3_mock(mock_s3)
            mock_pii_fac.return_value = _empty_pii_mock()
            mock_dynamo_fac.return_value = _empty_dynamo_mock()

            result = _handler.erasure_handler(_make_teardown_event(), None)

        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["environment"] == "staging"
        assert body["tenant_id"] == "smoketest"

    def test_dev_env_proceeds(self, monkeypatch):
        """ENVIRONMENT=dev must flow past the env gate."""
        monkeypatch.setattr(_handler, "ENVIRONMENT", "dev")

        with patch("contract_agent.handler._get_chromadb_client") as mock_chroma_fac, \
             patch("contract_agent.handler._s3_client") as mock_s3, \
             patch("contract_agent.handler.get_pii_store") as mock_pii_fac, \
             patch("contract_agent.handler.get_dynamo_store") as mock_dynamo_fac:
            mock_chroma_fac.return_value = _chroma_client_mock(missing=True)
            _empty_s3_mock(mock_s3)
            mock_pii_fac.return_value = _empty_pii_mock()
            mock_dynamo_fac.return_value = _empty_dynamo_mock()

            result = _handler.erasure_handler(_make_teardown_event(), None)

        assert result["statusCode"] == 200
        assert json.loads(result["body"])["environment"] == "dev"


# =============================================================
# Tenant ID validation
# =============================================================


class TestTeardownTenantIdValidation:
    """The tenant_id regex guard must reject path-traversal
    payloads, empty strings, and missing values."""

    @pytest.mark.parametrize("bad_tenant_id", [
        "../etc/passwd",
        "tenant;DROP TABLE",
        "tenant with space",
        "tenant/with/slash",
        "a" * 100,  # > 64 chars
        "",
        None,
    ])
    def test_invalid_tenant_id_returns_400(self, monkeypatch, bad_tenant_id):
        """
        Mutation probe: if _SAFE_ID_RE validation is removed, path-
        traversal / oversize tenant_ids are forwarded to the
        destructive helpers and this test fails on statusCode.

        The regex guard is the difference between a safe direct-
        invoke utility and a tool that can be abused to drop
        arbitrary DynamoDB rows.
        """
        monkeypatch.setattr(_handler, "ENVIRONMENT", "dev")

        with patch("contract_agent.handler._get_chromadb_client") as mock_chroma_fac, \
             patch("contract_agent.handler._s3_client") as mock_s3, \
             patch("contract_agent.handler.get_pii_store") as mock_pii_fac, \
             patch("contract_agent.handler.get_dynamo_store") as mock_dynamo_fac:

            event = _make_teardown_event(tenant_id=bad_tenant_id)
            result = _handler.erasure_handler(event, None)

        assert result["statusCode"] == 400, (
            f"tenant_id={bad_tenant_id!r} must be rejected"
        )
        # No destructive factory fired.
        mock_chroma_fac.assert_not_called()
        mock_pii_fac.assert_not_called()
        mock_dynamo_fac.assert_not_called()
        mock_s3.list_objects_v2.assert_not_called()

    def test_valid_tenant_id_proceeds(self, monkeypatch):
        """Valid tenant_id ('smoketest') flows past validation."""
        monkeypatch.setattr(_handler, "ENVIRONMENT", "dev")
        with patch("contract_agent.handler._get_chromadb_client") as mock_chroma_fac, \
             patch("contract_agent.handler._s3_client") as mock_s3, \
             patch("contract_agent.handler.get_pii_store") as mock_pii_fac, \
             patch("contract_agent.handler.get_dynamo_store") as mock_dynamo_fac:
            mock_chroma_fac.return_value = _chroma_client_mock(missing=True)
            _empty_s3_mock(mock_s3)
            mock_pii_fac.return_value = _empty_pii_mock()
            mock_dynamo_fac.return_value = _empty_dynamo_mock()

            result = _handler.erasure_handler(
                _make_teardown_event("smoketest"), None,
            )

        assert result["statusCode"] == 200
        assert json.loads(result["body"])["tenant_id"] == "smoketest"


# =============================================================
# Happy path — all 5 steps execute, counts land in response
# =============================================================


class TestTeardownHappyPath:
    """Every step executes, counts surface in the response body,
    errors list is empty."""

    def test_happy_path_all_steps_execute(self, monkeypatch):
        """
        Populates each store with 1 item per prefix so each step
        has something to delete. Asserts the response counts.
        """
        monkeypatch.setattr(_handler, "ENVIRONMENT", "dev")

        # ChromaDB: all 7 deletes succeed.
        chroma = MagicMock()
        chroma.delete_collection.return_value = None

        # S3: 2 objects under tenant prefix.
        s3_mock = MagicMock()
        s3_mock.list_objects_v2.return_value = {
            "Contents": [
                {"Key": "smoketest/doc1.pdf"},
                {"Key": "smoketest/doc2.pdf"},
            ],
            "IsTruncated": False,
        }
        s3_mock.delete_objects.return_value = {"Errors": []}

        # PII: 3 rows.
        pii_mock = MagicMock()
        pii_mock.table.query.return_value = {
            "Items": [
                {"PK": "TENANT#smoketest", "SK": "PII#a.pdf"},
                {"PK": "TENANT#smoketest", "SK": "PII#b.pdf"},
                {"PK": "TENANT#smoketest", "SK": "PII#c.pdf"},
            ],
            "LastEvaluatedKey": None,
        }

        # Tenant data: 5 rows (session, audit, config, extcache,
        # extbudget — representing all the categories).
        dynamo_mock = MagicMock()
        dynamo_mock.table.query.return_value = {
            "Items": [
                {"PK": "TENANT#smoketest", "SK": "SESSION#s1"},
                {"PK": "TENANT#smoketest", "SK": "AUDIT#s1#2026-01-01T00:00:00.000Z"},
                {"PK": "TENANT#smoketest", "SK": "CONFIG#rbac"},
                {"PK": "TENANT#smoketest", "SK": "EXTCACHE#abc"},
                {"PK": "TENANT#smoketest", "SK": "EXTBUDGET#2026-04"},
            ],
            "LastEvaluatedKey": None,
        }

        with patch("contract_agent.handler._get_chromadb_client", return_value=chroma), \
             patch("contract_agent.handler._s3_client", s3_mock), \
             patch("contract_agent.handler.get_pii_store", return_value=pii_mock), \
             patch("contract_agent.handler.get_dynamo_store", return_value=dynamo_mock):

            result = _handler.erasure_handler(_make_teardown_event(), None)

        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        assert body["collections_deleted"] == 7, (
            "All 7 sensitivity levels (0..6) must be dropped"
        )
        assert body["s3_objects_deleted"] == 2
        assert body["pii_mappings_deleted"] == 3
        assert body["tenant_data_deleted"] == 5
        assert body["errors"] == []
        assert body["audit_record_id"], "audit_record_id must be populated"
        # The final audit record was written.
        dynamo_mock.append_audit.assert_called_once()
        # HMAC + version present.
        audit_args = dynamo_mock.append_audit.call_args
        audit_payload = audit_args[0][2]
        assert "content_hmac" in audit_payload
        assert audit_payload["content_hmac"], "HMAC must be non-empty"
        assert audit_payload["hmac_key_version"] == _cfg.AUDIT_HMAC_KEY_VERSION
        assert audit_payload["action"] == "tenant_teardown"
        assert audit_payload["environment"] == "dev"


# =============================================================
# Partial failure — one step fails, others complete
# =============================================================


class TestTeardownPartialFailure:
    """If one step fails, other steps still execute and errors
    surface in the response. No step silently skipped."""

    def test_chromadb_fails_others_succeed(self, monkeypatch):
        """ChromaDB client init fails → other 4 steps still run.

        Mirrors DEC-046 Step C2 partial-failure discipline: data-
        layer errors are collected and returned, not raised.
        """
        monkeypatch.setattr(_handler, "ENVIRONMENT", "dev")

        # ChromaDB client init throws
        def _chroma_boom(path):
            raise Exception("EFS not mounted")

        s3_mock = MagicMock()
        s3_mock.list_objects_v2.return_value = {
            "Contents": [{"Key": "smoketest/only.pdf"}],
            "IsTruncated": False,
        }
        s3_mock.delete_objects.return_value = {"Errors": []}

        pii_mock = MagicMock()
        pii_mock.table.query.return_value = {
            "Items": [{"PK": "TENANT#smoketest", "SK": "PII#a.pdf"}],
            "LastEvaluatedKey": None,
        }

        dynamo_mock = MagicMock()
        dynamo_mock.table.query.return_value = {
            "Items": [{"PK": "TENANT#smoketest", "SK": "SESSION#s"}],
            "LastEvaluatedKey": None,
        }

        with patch("contract_agent.handler._get_chromadb_client", side_effect=_chroma_boom), \
             patch("contract_agent.handler._s3_client", s3_mock), \
             patch("contract_agent.handler.get_pii_store", return_value=pii_mock), \
             patch("contract_agent.handler.get_dynamo_store", return_value=dynamo_mock):

            result = _handler.erasure_handler(_make_teardown_event(), None)

        assert result["statusCode"] == 200, (
            "Partial failure must still return 200; errors list"
            " surfaces the failed step"
        )
        body = json.loads(result["body"])
        assert body["collections_deleted"] == 0
        assert body["s3_objects_deleted"] == 1, (
            "S3 must still run after ChromaDB failure"
        )
        assert body["pii_mappings_deleted"] == 1, (
            "PII must still run after ChromaDB failure"
        )
        assert body["tenant_data_deleted"] == 1, (
            "Tenant data must still run after ChromaDB failure"
        )
        assert any("ChromaDB" in e for e in body["errors"])


# =============================================================
# Deletion order — step 4 (tenant data) AFTER step 3 (PII)
# AFTER step 2 (S3) AFTER step 1 (ChromaDB). Audit is LAST.
# =============================================================


class TestTeardownDeletionOrder:
    """DEC-025 data-first / mappings-last discipline preserved
    across the teardown path. Verified via call-order tracking."""

    def test_audit_record_written_last(self, monkeypatch):
        """
        Mutation probe: if step 5 (audit) fires before step 4
        (tenant-data sweep), the sweep would delete the audit row
        we just wrote and the test fails on call-order.

        Tracks call order across stores via a shared list to
        guarantee strict ordering, not just that all 5 steps
        happened.
        """
        monkeypatch.setattr(_handler, "ENVIRONMENT", "dev")

        call_order = []

        chroma = MagicMock()
        def _record_chroma_delete(name):
            call_order.append(("chroma_delete_collection", name))
        chroma.delete_collection.side_effect = _record_chroma_delete

        s3_mock = MagicMock()
        def _record_s3_list(**kwargs):
            call_order.append(("s3_list", kwargs.get("Prefix")))
            return {
                "Contents": [{"Key": "smoketest/doc.pdf"}],
                "IsTruncated": False,
            }
        def _record_s3_delete(**kwargs):
            call_order.append(("s3_delete_objects", None))
            return {"Errors": []}
        s3_mock.list_objects_v2.side_effect = _record_s3_list
        s3_mock.delete_objects.side_effect = _record_s3_delete

        pii_mock = MagicMock()
        def _record_pii_query(**kwargs):
            call_order.append(("pii_query", None))
            return {
                "Items": [{"PK": "TENANT#smoketest", "SK": "PII#a.pdf"}],
                "LastEvaluatedKey": None,
            }
        def _record_pii_delete(Key):
            call_order.append(("pii_delete_item", Key.get("SK")))
        pii_mock.table.query.side_effect = _record_pii_query
        pii_mock.table.delete_item.side_effect = _record_pii_delete

        dynamo_mock = MagicMock()
        def _record_dynamo_query(**kwargs):
            call_order.append(("dynamo_query", None))
            return {
                "Items": [{"PK": "TENANT#smoketest", "SK": "SESSION#s"}],
                "LastEvaluatedKey": None,
            }
        def _record_dynamo_delete(Key):
            call_order.append(("dynamo_delete_item", Key.get("SK")))
        def _record_dynamo_audit(tenant_id, session_id, record):
            call_order.append(("dynamo_append_audit", record.get("action")))
        dynamo_mock.table.query.side_effect = _record_dynamo_query
        dynamo_mock.table.delete_item.side_effect = _record_dynamo_delete
        dynamo_mock.append_audit.side_effect = _record_dynamo_audit

        with patch("contract_agent.handler._get_chromadb_client", return_value=chroma), \
             patch("contract_agent.handler._s3_client", s3_mock), \
             patch("contract_agent.handler.get_pii_store", return_value=pii_mock), \
             patch("contract_agent.handler.get_dynamo_store", return_value=dynamo_mock):

            result = _handler.erasure_handler(_make_teardown_event(), None)

        assert result["statusCode"] == 200

        # Index the first occurrence of each meaningful event.
        idx_chroma = next(i for i, c in enumerate(call_order)
                          if c[0] == "chroma_delete_collection")
        idx_s3 = next(i for i, c in enumerate(call_order)
                      if c[0] == "s3_list")
        idx_pii = next(i for i, c in enumerate(call_order)
                       if c[0] == "pii_query")
        idx_pii_del = next(i for i, c in enumerate(call_order)
                           if c[0] == "pii_delete_item")
        idx_dynamo_q = next(i for i, c in enumerate(call_order)
                            if c[0] == "dynamo_query")
        idx_dynamo_del = next(i for i, c in enumerate(call_order)
                              if c[0] == "dynamo_delete_item")
        idx_audit = next(i for i, c in enumerate(call_order)
                         if c[0] == "dynamo_append_audit")

        # Step 1 < Step 2 < Step 3 < Step 4 < Step 5
        assert idx_chroma < idx_s3, "ChromaDB must run before S3"
        assert idx_s3 < idx_pii, "S3 must run before PII"
        assert idx_pii < idx_pii_del, "PII query precedes PII delete"
        assert idx_pii_del < idx_dynamo_q, (
            "PII deletion completes before tenant-data sweep — "
            "DEC-025 data-first / mappings-last. Swapping steps "
            "3 and 4 trips this assertion."
        )
        assert idx_dynamo_q < idx_dynamo_del
        assert idx_dynamo_del < idx_audit, (
            "Audit record must be written AFTER the tenant-data "
            "sweep — otherwise the sweep would delete the audit "
            "row we just wrote."
        )


# =============================================================
# Event-shape routing — GDPR path vs teardown path
# =============================================================


class TestTeardownEventRouting:
    """The action-flag branch must only fire when the payload
    carries {'action': 'tenant_teardown'}. Standard GDPR events
    must still reach the subject-scoped erasure path."""

    def test_gdpr_event_takes_existing_subject_path(self, monkeypatch):
        """
        Mutation probe: if the routing branch matches on anything
        other than {'action': 'tenant_teardown'}, a GDPR API
        Gateway event would be swallowed and this test fails
        because the tenant_teardown helper would be called (or
        the subject-id validation would not).

        The pathParameters + requestContext payload is the
        canonical GDPR erasure shape (see test_erasure_handler).
        """
        monkeypatch.setattr(_handler, "ENVIRONMENT", "dev")

        with patch("contract_agent.handler._get_chromadb_client") as mock_chroma_fac, \
             patch("contract_agent.handler._s3_client") as mock_s3, \
             patch("contract_agent.handler.get_pii_store") as mock_pii_fac, \
             patch("contract_agent.handler.get_dynamo_store") as mock_dynamo_fac, \
             patch("contract_agent.handler._tenant_teardown") as mock_teardown:

            mock_pii = MagicMock()
            mock_pii.table.query.return_value = {"Items": []}
            mock_pii.delete_by_subject_ids.return_value = 0
            mock_pii_fac.return_value = mock_pii
            mock_dyn = _empty_dynamo_mock()
            mock_dynamo_fac.return_value = mock_dyn
            mock_chroma_fac.return_value = MagicMock()

            gdpr_event = {
                "pathParameters": {"subject_id": "subj-uuid-123"},
                "requestContext": {
                    "authorizer": {"tenant_id": "tenant_abc", "role": "admin"},
                },
            }
            result = _handler.erasure_handler(gdpr_event, None)

        # Canonical GDPR path returns 200.
        assert result["statusCode"] == 200
        body = json.loads(result["body"])
        # GDPR path response keys — NOT teardown response keys.
        assert "erased" in body
        assert "subject_id" in body
        # teardown helper was NOT called.
        mock_teardown.assert_not_called()

    def test_teardown_action_routes_to_teardown_helper(self, monkeypatch):
        """The action=tenant_teardown payload reaches
        _tenant_teardown, not the GDPR subject-scoped path."""
        monkeypatch.setattr(_handler, "ENVIRONMENT", "dev")

        with patch("contract_agent.handler._tenant_teardown") as mock_teardown:
            mock_teardown.return_value = {
                "statusCode": 200,
                "body": json.dumps({"tenant_id": "smoketest", "ok": True}),
            }
            event = _make_teardown_event()
            result = _handler.erasure_handler(event, None)

        mock_teardown.assert_called_once()
        passed_event = mock_teardown.call_args[0][0]
        assert passed_event["action"] == "tenant_teardown"
        assert passed_event["tenant_id"] == "smoketest"
        assert result["statusCode"] == 200

    def test_arbitrary_action_does_not_route_to_teardown(self, monkeypatch):
        """Payloads with unrecognized 'action' values fall through
        to the GDPR path (not the teardown path)."""
        monkeypatch.setattr(_handler, "ENVIRONMENT", "dev")

        with patch("contract_agent.handler._tenant_teardown") as mock_teardown:
            event = {"action": "something_else", "tenant_id": "t1"}
            result = _handler.erasure_handler(event, None)

        mock_teardown.assert_not_called()
        # Falls through to GDPR path, which 400s on missing
        # pathParameters / subject_id.
        assert result["statusCode"] == 400


# =============================================================
# Audit payload content
# =============================================================


class TestTeardownAuditPayload:
    """The teardown audit record must carry the mandatory HMAC
    fields and the counts from all 4 deletion steps."""

    def test_audit_record_contains_counts_and_hmac(self, monkeypatch):
        monkeypatch.setattr(_handler, "ENVIRONMENT", "dev")

        chroma = MagicMock()
        chroma.delete_collection.return_value = None
        s3_mock = MagicMock()
        s3_mock.list_objects_v2.return_value = {
            "Contents": [{"Key": "smoketest/f.pdf"}],
            "IsTruncated": False,
        }
        s3_mock.delete_objects.return_value = {"Errors": []}
        pii_mock = MagicMock()
        pii_mock.table.query.return_value = {
            "Items": [{"PK": "TENANT#smoketest", "SK": "PII#x.pdf"}],
            "LastEvaluatedKey": None,
        }
        dynamo_mock = MagicMock()
        dynamo_mock.table.query.return_value = {
            "Items": [
                {"PK": "TENANT#smoketest", "SK": "SESSION#a"},
                {"PK": "TENANT#smoketest", "SK": "AUDIT#a#2026-01-01T00:00:00.000Z"},
            ],
            "LastEvaluatedKey": None,
        }

        with patch("contract_agent.handler._get_chromadb_client", return_value=chroma), \
             patch("contract_agent.handler._s3_client", s3_mock), \
             patch("contract_agent.handler.get_pii_store", return_value=pii_mock), \
             patch("contract_agent.handler.get_dynamo_store", return_value=dynamo_mock):

            result = _handler.erasure_handler(_make_teardown_event(), None)

        assert result["statusCode"] == 200
        # The audit call carries the step counts + HMAC.
        audit_call = dynamo_mock.append_audit.call_args
        tenant_id_arg, category_arg, record_arg = audit_call[0]
        assert tenant_id_arg == "smoketest"
        assert category_arg == "teardown"
        assert record_arg["action"] == "tenant_teardown"
        assert record_arg["environment"] == "dev"
        assert record_arg["collections_deleted"] == 7
        assert record_arg["s3_objects_deleted"] == 1
        assert record_arg["pii_mappings_deleted"] == 1
        assert record_arg["tenant_data_deleted"] == 2
        assert record_arg["errors"] == []
        assert record_arg["content_hmac"], "HMAC field must be populated"
        assert record_arg["hmac_key_version"] == _cfg.AUDIT_HMAC_KEY_VERSION
