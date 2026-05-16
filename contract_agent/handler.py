import os
import re
import time
import json
import logging
import tempfile
from datetime import date
from typing import Optional

import boto3
import botocore.exceptions

from contract_agent.config import (
    RUNTIME, DYNAMODB_TABLE, S3_BUCKET, S3_BUCKET_OWNER, PII_TABLE,
    CHROMADB_PATH, AWS_REGION, S3_CLIENT_CONFIG, today_iso,
    AUDIT_HMAC_KEY_VERSION,
)
# T135: upload_lock wire-up. Single-writer enforcement at the application
# layer per DEC-067 § "Long-term reversion plan" + design § 4. Query path
# (lambda_handler) does PHASE-1 + PHASE-3 check; Ingestion + Erasure do
# acquire/try/finally release. Three distinct fail-modes per design § 4.8:
# - Query → 503 with Retry-After (fail-closed: never serve a read under
#   uncertainty when a writer might be mid-flight)
# - Ingestion → in-Lambda backoff retry (design § 4.6, 4 attempts /
#   5+15+45s sleeps) then UploadLockHeldException → SQS redelivers
# - Erasure → 503 with Retry-After (synchronous API path; client retries)
from contract_agent.upload_lock import (
    UploadLockHeldException,
    get_upload_lock,
    MAX_DURATION_S_ERASURE,
    MAX_DURATION_S_INGESTION,
)
# NOTE: This import creates a dependency chain: handler → upload_validator → ingest.
# If ingest.py fails to import (e.g., missing chromadb/sentence-transformers),
# ALL handlers in this module fail — not just ingestion_handler.
# Acceptable for container-deployed Lambda (shared image), but if the auth
# Lambda ever imports this module, it must be decoupled.
from contract_agent.data.upload_validator import (
    validate_upload, scan_for_malware, _SAFE_FILENAME_RE,
)
from contract_agent.agent import handle_message
from contract_agent.data.contract import ContractSource
from contract_agent.data.ingest import ingest_file
from contract_agent.data.pii import get_pii_store
from contract_agent.state import get_store
from contract_agent.state.local_store import LocalStore
from contract_agent.state.dynamo_store import get_dynamo_store
from contract_agent.compliance import decorate_output, build_audit_record, _hmac_content
from contract_agent.prompts.system_prompt import PROMPT_VERSION
from contract_agent.logging_utils import hash_filename

logger = logging.getLogger(__name__)

# ---- Input validation ----
# session_id and book_type come from request body (untrusted).
# Restrict to safe characters to prevent path traversal (LocalStore)
# and DynamoDB key injection (DynamoStore).
_SAFE_ID_RE = re.compile(r'^[a-zA-Z0-9_\-]{1,64}$')
# PF-01: _SAFE_FILENAME_RE imported from upload_validator (includes Cyrillic for BG project)
_VALID_BOOK_TYPES = frozenset({"red", "yellow", "silver", "gold", "mdb", "white"})
_ERASURE_ROLES = frozenset({"admin", "tech_lead"})
# Whitepaper Section 4.4: sensitivity levels 0-6 (M-01)
MAX_SENSITIVITY_LEVEL = 7  # range(MAX_SENSITIVITY_LEVEL) → 0..6

# Module-level S3 client (Sonar S6243: reuse across Lambda invocations,
# S7618: explicit timeouts to prevent hanging)
_s3_client = boto3.client("s3", region_name=AWS_REGION, config=S3_CLIENT_CONFIG)


class TenantScopedPiiStore:
    """Adapter that binds a tenant_id to a DynamoPiiStore.

    ingest_file() calls pii_store.save_mappings(source_file, mappings) with 2 args.
    DynamoPiiStore.save_mappings(source_file, mappings, tenant_id) takes 3 args.
    This adapter holds tenant_id and forwards all calls, bridging the gap.
    """

    def __init__(self, inner, tenant_id):
        self._inner = inner
        self._tenant_id = tenant_id

    def save_mappings(self, source_file, mappings):
        self._inner.save_mappings(source_file, mappings, self._tenant_id)

    def get_mappings(self, source_file):
        return self._inner.get_mappings(source_file, self._tenant_id)

    def get_subject_ids(self, source_file):
        return self._inner.get_subject_ids(source_file, self._tenant_id)

    def delete_by_subject_ids(self, subject_uuids):
        # Note: DynamoPiiStore takes (tenant_id, subject_uuids) — arg order differs
        return self._inner.delete_by_subject_ids(self._tenant_id, subject_uuids)

    def delete_file_mappings(self, source_file):
        return self._inner.delete_file_mappings(source_file, self._tenant_id)


def _validate_session_id(raw: str) -> str:
    """Validate and return session_id, or raise ValueError."""
    if not raw or not _SAFE_ID_RE.match(raw):
        raise ValueError(f"Invalid session_id format: {raw!r}")
    return raw


# ============================================================
# T135 — upload-lock helpers (used by Query / Ingestion / Erasure paths)
#
# These helpers exist in handler.py (NOT auth.py) because:
#   1. auth.py is the standalone-deployed Lambda Authorizer (DEC-026).
#      It has ZERO `from contract_agent.*` imports, enforced by the
#      AST-walker invariant test TestDec026StandaloneInvariant. The
#      tenant-id extractor used by the application handlers must NOT
#      live in auth.py — adding it there is fine for the authorizer's
#      own use, but the application handlers cannot import auth.py
#      without breaking the package-boundary discipline. Keeping the
#      helper local to handler.py keeps both deployment units clean.
#   2. The 503 builders are handler-specific concerns (Retry-After
#      clamping, design § 4.5 / § 4.7 body shapes). They have no place
#      in upload_lock.py — that module is the primitive, not the
#      HTTP-response shape.
# ============================================================


def _extract_tenant_id_from_authorizer(event) -> str:
    """Extract tenant_id from the Lambda authorizer context.

    SECURITY INVARIANT: tenant_id MUST come from
    ``event["requestContext"]["authorizer"]["tenant_id"]``, set by the
    REQUEST-type Cognito authorizer at S20 `9e690fd`. It MUST NEVER
    come from request body, query string, path parameter, or cookie.
    Accepting tenant_id from any client-controllable surface would let
    any authenticated user impersonate another tenant — a complete
    tenant-isolation bypass.

    S01 (Pass-1 P2 security): the helper now also enforces the
    ``_SAFE_ID_RE`` regex (``^[a-zA-Z0-9_\\-]{1,64}$``) — identical
    pattern to ``auth.py:49 _SAFE_TENANT_RE`` — as belt-and-braces
    against authorizer drift. The authorizer at auth.py is the primary
    enforcement layer (it rejects malformed tenant_ids BEFORE Lambda
    invocation per S20 `9e690fd`); this regex is the second line of
    defense against a contract drift between auth.py and handler.py.
    Without this, a compromised / buggy authorizer that emits a
    tenant_id with whitespace / NULL bytes / path-traversal / >64-char
    length would have its value reflected into the 503 response body
    AND flow into ChromaDB collection-name construction. The
    ``dynamodb:LeadingKeys`` IAM scoping mitigates the worst-case
    cross-tenant data leak, but this regex closes the input-validation
    gap independently.

    Raises:
        KeyError: if the authorizer context is missing, malformed, or
            fails ``_SAFE_ID_RE`` validation. The caller must catch
            and return 403; downstream callers (handle_message,
            ingest_file, erasure pipeline) MUST NEVER see this
            exception — fail-closed at the handler boundary.
    """
    # Deliberately uses dict-key access (not .get()) so a missing key
    # raises KeyError at the precise miss-point — easier to debug than
    # a None propagating into a downstream call.
    authorizer = event["requestContext"]["authorizer"]
    tenant_id = authorizer["tenant_id"]
    if not tenant_id or not isinstance(tenant_id, str):
        # Belt-and-braces: the authorizer at auth.py:268-271 already
        # validates _SAFE_TENANT_RE; this is the second line of defense
        # against a contract drift between the two modules.
        raise KeyError("tenant_id missing or non-string in authorizer context")
    # S01: regex validation. _SAFE_ID_RE at line 58 carries the same
    # pattern as auth.py:49 _SAFE_TENANT_RE — we reuse the existing
    # constant (rather than duplicating) since session_id and tenant_id
    # share the same constraint shape. Cross-ref: auth.py:49 (primary
    # enforcement); DEC-026 (auth.py is a SEPARATE deployment unit,
    # so we cannot import its constant — we maintain regex parity by
    # comment + a sibling test pinning both modules to the same
    # pattern).
    if not _SAFE_ID_RE.match(tenant_id):
        raise KeyError(
            "tenant_id failed _SAFE_ID_RE validation in authorizer context"
        )
    return tenant_id


def _build_lock_503_response(
    error_code: str,
    estimated_release_s: Optional[int] = None,
    tenant_id: str = "",
    holder: Optional[str] = None,
) -> dict:
    """Construct the API Gateway 503 response for a lock-held situation.

    Per design § 4.5 / § 4.7:
      - Retry-After header is clamped to [5, 60] inclusive. Never less
        than 5s (avoids tight retry storms); never more than 60s (keeps
        the frontend responsive — the client learns about release within
        60s of it happening).
      - Body carries the structured error code so the frontend can
        distinguish "upload-in-progress" (informational, transient) from
        "lock_check_failed" (infrastructure issue, escalate).
      - tenant_id is OPTIONAL in the body — included on the
        `upload_in_progress` / `upload_in_progress_after_handle_open`
        paths so the frontend can label the message; omitted on
        `lock_check_failed` paths because the frontend never needs it
        when DynamoDB itself is the problem.

    Args:
        error_code: one of the design-named error strings:
            ``"upload_in_progress"`` (PHASE-1 lock held),
            ``"upload_in_progress_after_handle_open"`` (PHASE-3 TOCTOU
            abort), ``"lock_check_failed"`` (PHASE-1 DynamoDB error),
            ``"lock_check_failed_at_phase_3"`` (PHASE-3 DynamoDB error).
            See design § 4.5 and § 4.8.
        estimated_release_s: When known (lock-held paths), the seconds
            until ``expires_at``. The Retry-After header is clamped from
            this. When unknown (DynamoDB-error paths), pass None and the
            header defaults to 30s.
        tenant_id: optional, only included on lock-held paths.
        holder: optional ``held_by_function`` diagnostic for the body.

    Returns:
        Lambda proxy-integration response dict with statusCode=503,
        Content-Type/Retry-After headers, JSON body.
    """
    if estimated_release_s is not None:
        retry_after_s = max(5, min(60, estimated_release_s))
    else:
        # DynamoDB-error path: 30s is the design § 4.5 fail-closed default
        # (long enough for transient throttling, short enough that the
        # frontend learns about resolution quickly).
        retry_after_s = 30

    body: dict = {"error": error_code}
    if tenant_id:
        body["tenant_id"] = tenant_id
    if estimated_release_s is not None:
        body["estimated_release_s"] = estimated_release_s
    if holder is not None:
        body["holder"] = holder

    return {
        "statusCode": 503,
        "headers": {
            "Content-Type": "application/json",
            "Retry-After": str(retry_after_s),
        },
        "body": json.dumps(body, ensure_ascii=False),
    }


def _validate_book_type(raw) -> str:
    """Validate book_type filter. Returns None if not set."""
    if raw is None:
        return None
    if raw not in _VALID_BOOK_TYPES:
        raise ValueError(f"Invalid book_type: {raw!r}")
    return raw


def lambda_handler(event, context):
    """AWS Lambda entry point."""
    # H-02: guard against malformed JSON body
    body = event.get("body", "{}")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (json.JSONDecodeError, TypeError):
            return {"statusCode": 400, "body": json.dumps({"error": "Malformed request body"})}

    # ---- Input validation (C-01: path traversal prevention) ----
    try:
        session_id = _validate_session_id(body.get("session_id", "default"))
        book_type = _validate_book_type(body.get("book_type"))
    except ValueError as e:
        logger.warning("Input validation failed: %s", e)
        return {"statusCode": 400, "body": json.dumps({"error": "Invalid input parameters"})}

    user_message = body.get("message", "")

    store = get_store()

    if RUNTIME == "lambda":
        # ---- Auth context extraction (C-02: guard against missing auth) ----
        # SECURITY INVARIANT: tenant_id NEVER comes from the request body.
        # Uses _extract_tenant_id_from_authorizer (T135) so the load-bearing
        # invariant has one canonical extractor — drift between Query /
        # Erasure paths cannot silently form.
        try:
            tenant_id = _extract_tenant_id_from_authorizer(event)
            authorizer = event["requestContext"]["authorizer"]
        except (KeyError, TypeError):
            logger.error("Missing or malformed authorizer context in request")
            return {"statusCode": 403, "body": json.dumps({"error": "Unauthorized"})}

        # ---- T135 PHASE 1 — upload-lock pre-check (design § 4.5) ----
        # Before opening any SQLite read transaction, check whether an
        # Ingestion or Erasure writer holds the per-tenant lock. If so,
        # return 503 with Retry-After (clamped to [5, 60]) so the client
        # backs off — DELETE-mode SQLite has no snapshot isolation for
        # readers under a concurrent writer.
        #
        # Fail-closed posture (DEC-020, design § 4.8): if check() raises
        # ANY botocore.exceptions.ClientError, we return 503 with
        # error="lock_check_failed". We deliberately do NOT proceed to
        # query under uncertainty — DELETE-mode SQLite + concurrent
        # writer can return torn pages or SQLITE_BUSY mid-transaction.
        try:
            upload_lock = get_upload_lock()
            lock_state = upload_lock.check(tenant_id)
        except botocore.exceptions.ClientError:
            logger.exception("phase_1_lock_check_failed")
            return _build_lock_503_response("lock_check_failed")
        if lock_state is not None:
            return _build_lock_503_response(
                "upload_in_progress",
                estimated_release_s=lock_state["estimated_release_s"],
                tenant_id=tenant_id,
                holder=lock_state.get("held_by_function"),
            )

        messages = store.load_session(tenant_id, session_id)

        # Load contract_context from DynamoDB tenant config (ADR #13, Section 10.4)
        book_context = store.get_tenant_config(tenant_id, "book_context")
        contract_context = ""
        if isinstance(book_context, dict):
            contract_context = book_context.get("contract_context", "")
        elif book_context is not None:
            logger.warning("Unexpected book_context type for tenant %s: %s", tenant_id, type(book_context))

        # Load RBAC config to determine allowed sensitivity levels
        rbac_config = store.get_tenant_config(tenant_id, "rbac")
        user_role = authorizer.get("role")
        if not user_role:
            logger.warning("No role claim in JWT for tenant %s session %s, defaulting to viewer",
                           tenant_id, session_id)
            user_role = "viewer"
        allowed_levels = _get_allowed_levels(rbac_config, user_role)

        data_source = ContractSource(
            tenant_id=tenant_id,
            allowed_levels=allowed_levels,
            book_type_filter=book_type,
        )

        # ---- T135 PHASE 3 — TOCTOU re-check (design § 4.5) ----
        # ContractSource construction above opens the ChromaDB
        # PersistentClient and calls get_collection() — which under
        # SQLite DELETE-mode takes a SHARED OS file-lock on the .sqlite3
        # file. A second check from inside the held read transaction
        # closes the TOCTOU window where an Ingestion writer could have
        # acquired between PHASE 1 (line ~278) and the get_collection()
        # call site. If the writer landed during that window, abandon
        # the read and return 503 — design § 4.5 explicit. Cost: one
        # extra DynamoDB GetItem (~5-10ms warm under P01 retry budget).
        #
        # Distinct error string from PHASE 1's "upload_in_progress" so
        # operator monitoring can distinguish the two paths — useful for
        # diagnosing how often the TOCTOU window is actually hit in
        # production (expected: very rare under DynamoDB's strongly-
        # consistent read; the design names this as defense-in-depth).
        try:
            lock_state = upload_lock.check(tenant_id)
        except botocore.exceptions.ClientError:
            logger.exception("phase_3_lock_check_failed")
            return _build_lock_503_response("lock_check_failed_at_phase_3")
        if lock_state is not None:
            return _build_lock_503_response(
                "upload_in_progress_after_handle_open",
                estimated_release_s=lock_state["estimated_release_s"],
                tenant_id=tenant_id,
                holder=lock_state.get("held_by_function"),
            )
    else:
        messages = store.load_session(session_id)
        # Local dev mode has no fixture file. The legacy local_context.yaml
        # fixture was deleted in Phase A (commit 7114cb8); the
        # load_local_context() wrapper that read it was removed in Phase B
        # (commit f02a6b8). The agent runs with empty contract_context and
        # falls back to the no-project-context path in build_system_prompt.
        contract_context = ""
        # M-03: pass book_type in local mode too
        data_source = ContractSource(book_type_filter=book_type)

    # H-01: wrap handle_message in try/except for graceful degradation
    # Phase C: thread tenant_id + session_id so search_external_case_law
    # can route tenant-scoped cache keys and budget counters.
    try:
        response_text, messages, metadata = handle_message(
            user_message, messages, data_source,
            contract_context=contract_context,
            tenant_id=tenant_id if RUNTIME == "lambda" else "",
            session_id=session_id,
        )
    except Exception as e:
        logger.error("handle_message failed: %s", e, exc_info=True)
        return {"statusCode": 500, "body": json.dumps({"error": "Internal processing error"})}

    audit = build_audit_record(
        response_text,
        session_id=session_id,
        prompt_version=metadata.get("prompt_version", PROMPT_VERSION),
        tier=metadata.get("tier", ""),
        tools_called=metadata.get("tools_called", []),
    )

    if RUNTIME == "lambda":
        store.save_session(tenant_id, session_id, messages)
        store.append_audit(tenant_id, session_id, audit)
    else:
        store.save_session(session_id, messages)
        store.append_audit(session_id, audit)

    decorated = decorate_output(response_text)

    return {
        "statusCode": 200,
        "body": json.dumps(decorated, ensure_ascii=False)
    }


def run_local():
    """Local terminal mode for development."""
    import sys
    import io
    sys.stdin = io.TextIOWrapper(sys.stdin.buffer, encoding='utf-8', errors='replace')
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

    print("\nGovernium Contract Agent — Lambda-Ready Architecture")
    print(f"Runtime: {RUNTIME}")

    data_source = ContractSource()
    store = LocalStore()
    session_id = _validate_session_id("local_dev")  # L-02: validate even in dev
    messages = store.load_session(session_id)
    # No local fixture file — local dev runs with no contract_context.
    contract_context = ""

    print("Type 'quit' to exit, 'reset' to start new event.\n")

    while True:
        user_input = input("Engineer: ").strip()

        if user_input.lower() == 'quit':
            print("Session ended.")
            break

        if user_input.lower() == 'reset':
            messages = []
            store.save_session(session_id, messages)
            print("\n--- Conversation reset. ---\n")
            continue

        response_text, messages, metadata = handle_message(
            user_input, messages, data_source, contract_context=contract_context
        )

        audit = build_audit_record(
            response_text,
            session_id=session_id,
            prompt_version=metadata.get("prompt_version", PROMPT_VERSION),
            tier=metadata.get("tier", ""),
            tools_called=metadata.get("tools_called", []),
        )
        store.append_audit(session_id, audit)

        print(f"\n{'='*60}")
        print(response_text)
        print(f"{'='*60}\n")

        store.save_session(session_id, messages)


def _get_allowed_levels(rbac_config, user_role):
    """
    Determine which sensitivity levels a user role can access.

    Default RBAC template (from PM matrix, ADR #13):
      admin/tech_lead: 0-6 (all)
      pm/contract_manager: 0-5
      engineer/site_manager: 0-3
      viewer: 0 only

    If rbac_config is None (new tenant, not yet configured), default to
    the PM's RBAC matrix above.
    """
    DEFAULT_RBAC = {
        "admin": list(range(7)),
        "tech_lead": list(range(7)),
        "pm": list(range(6)),
        "contract_manager": list(range(6)),
        "engineer": list(range(4)),
        "site_manager": list(range(4)),
        "commissioning_manager": list(range(4)),
        "technical_manager": list(range(5)),
        "safety_officer": list(range(7)),  # needs HSE access
        "designer": [0, 1],
        "viewer": [0],
    }

    if rbac_config and "roles" in rbac_config:
        role_config = rbac_config["roles"].get(user_role)
        if role_config and "allowed_levels" in role_config:
            return role_config["allowed_levels"]

    return DEFAULT_RBAC.get(user_role, [0])


def _get_chromadb_client(path):
    """Create a ChromaDB PersistentClient. Isolated for testability."""
    import chromadb
    return chromadb.PersistentClient(path=path)


def _check_design_consent(dynamo_store, tenant_id, specialty):
    """Check if design copyright consent is valid for a specialty.
    Returns True if consent is verified and not expired, False otherwise.
    Extracted from ingestion_handler to reduce cognitive complexity."""
    consent = dynamo_store.get_design_consent(tenant_id, specialty)
    if not consent or not consent.get("consent_verified"):
        return False
    expiry = consent.get("expiry_date", "")
    if not expiry:
        return True  # No expiry set = perpetual consent
    try:
        date_str = expiry.split("T")[0] if "T" in expiry else expiry
        expiry_date = date.fromisoformat(date_str)
        return expiry_date >= date.fromisoformat(today_iso())
    except (ValueError, TypeError):
        logger.warning("Malformed expiry_date (first 20 chars: %s), treating as expired",
                       str(expiry)[:20])
        return False


# ============================================================
# Erasure helpers — extracted from erasure_handler (Sonar S3776: CC=64)
# ============================================================


def _erasure_parse_mappings(mappings_raw):
    """Parse PII mappings from DynamoDB item. Handles str, list, or other.
    Returns parsed list, or None if unparseable."""
    if isinstance(mappings_raw, list):
        return mappings_raw
    if isinstance(mappings_raw, str):
        try:
            return json.loads(mappings_raw)
        except (json.JSONDecodeError, TypeError):
            return None
    return None


def _erasure_find_affected_files(pii_store, tenant_id, subject_id):
    """Step A: Find source files containing PII for a subject.
    Returns (files_affected, errors)."""
    from boto3.dynamodb.conditions import Key
    files_affected = []
    errors = []

    query_kwargs = {
        "KeyConditionExpression": (
            Key("PK").eq(f"TENANT#{tenant_id}")
            & Key("SK").begins_with("PII#")
        ),
    }
    max_pages = 100
    page_count = 0
    try:
        while True:
            page_count += 1
            if page_count > max_pages:
                logger.error("Erasure PII scan exceeded %d pages, breaking", max_pages)
                errors.append(f"PII scan incomplete: exceeded {max_pages} page limit")
                break
            response = pii_store.table.query(**query_kwargs)
            for item in response.get("Items", []):
                mappings = _erasure_parse_mappings(item.get("mappings", "[]"))
                if mappings is None:
                    logger.warning("Skipping item with unparseable mappings: SK=%s",
                                   item.get("SK", "unknown"))
                    continue
                for m in mappings:
                    if m.get("uuid") == subject_id:
                        source = item.get("source", "")
                        if source and source not in files_affected and _SAFE_FILENAME_RE.match(source):
                            files_affected.append(source)
                        elif source and not _SAFE_FILENAME_RE.match(source):
                            logger.warning("Skipping unsafe source filename in PII mapping: %r", source[:100])
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            query_kwargs["ExclusiveStartKey"] = last_key
    except Exception as e:
        logger.error("Erasure step A (find files) failed: %s", e, exc_info=True)
        errors.append(f"PII file scan: {e}")

    return files_affected, errors


def _erasure_delete_chromadb_chunks(tenant_id, subject_id):
    """Step B: Delete ChromaDB chunks containing this subject.
    Returns (chunks_deleted, errors)."""
    chunks_deleted = 0
    errors = []
    try:
        chroma_client = _get_chromadb_client(CHROMADB_PATH)
        for level in range(MAX_SENSITIVITY_LEVEL):
            collection_name = f"tenant_{tenant_id}_level_{level}"
            try:
                collection = chroma_client.get_collection(name=collection_name)
            except Exception:
                continue
            try:
                all_data = collection.get(include=["metadatas"])
                ids_to_delete = []
                for i, meta in enumerate(all_data.get("metadatas", [])):
                    dsids_raw = meta.get("data_subject_ids", "[]")
                    try:
                        dsids = json.loads(dsids_raw) if isinstance(dsids_raw, str) else dsids_raw
                    except (json.JSONDecodeError, TypeError):
                        dsids = []
                    if subject_id in dsids:
                        ids_to_delete.append(all_data["ids"][i])
                if ids_to_delete:
                    collection.delete(ids=ids_to_delete)
                    chunks_deleted += len(ids_to_delete)
            except Exception as e:
                logger.error("Erasure ChromaDB collection %s error: %s", collection_name, e)
                errors.append(f"ChromaDB {collection_name}: {e}")
    except Exception as e:
        logger.error("Erasure step B (ChromaDB) failed: %s", e, exc_info=True)
        errors.append(f"ChromaDB initialization: {e}")
    return chunks_deleted, errors


def _erasure_delete_s3_objects(tenant_id, files_affected):
    """Step C: Delete S3 source documents.
    Returns (s3_deleted, errors)."""
    s3_deleted = 0
    errors = []
    for source_file in files_affected:
        try:
            _s3_client.delete_object(
                Bucket=S3_BUCKET,
                Key=f"{tenant_id}/{source_file}",
                ExpectedBucketOwner=S3_BUCKET_OWNER,
            )
            s3_deleted += 1
        except Exception as e:
            logger.warning(
                "S3 delete failed for tenant=%s file_hash=%s: %s",
                tenant_id, hash_filename(source_file), e,
            )
            errors.append(f"S3 delete {source_file}: {e}")
    return s3_deleted, errors


def _erasure_delete_external_artifacts(dynamo_store, tenant_id):
    """Step C2 (DEC-046): Delete external-search cache entries and
    budget counters for a tenant. Scans the tenant's partition for
    items whose SK begins with ``EXTCACHE#`` or ``EXTBUDGET#`` and
    deletes each one.

    Why this runs between S3 delete (Step C) and PII mapping delete
    (Step D): same discipline as the rest of the flow — data first,
    mappings last. External-search cache entries contain NORMALIZED
    English queries that may still reflect PII from the original
    Bulgarian question (even after the router's scrub, a UUID
    placeholder is derived from the original entity). Per GDPR Art.17
    completeness, they must be swept in the same erasure transaction.

    Returns ``(deleted, errors)``. Partial failure does NOT fail the
    erasure — we log and continue, matching the existing error
    handling discipline (e.g. Step C S3 failures).
    """
    from boto3.dynamodb.conditions import Key

    deleted = 0
    errors = []
    for sk_prefix in ("EXTCACHE#", "EXTBUDGET#"):
        query_kwargs = {
            "KeyConditionExpression": (
                Key("PK").eq(f"TENANT#{tenant_id}")
                & Key("SK").begins_with(sk_prefix)
            ),
            "ProjectionExpression": "PK, SK",
        }
        max_pages = 100
        page = 0
        try:
            while True:
                page += 1
                if page > max_pages:
                    logger.error(
                        "Erasure external sweep exceeded %d pages for "
                        "prefix=%s tenant=%s",
                        max_pages, sk_prefix, tenant_id,
                    )
                    errors.append(
                        f"External {sk_prefix} scan incomplete: exceeded "
                        f"{max_pages} page limit"
                    )
                    break
                response = dynamo_store.table.query(**query_kwargs)
                # P1-2 audit fix: response-shape drift from DynamoDB
                # is possible in edge cases (connection errors, boto3
                # version drift, malformed test mocks). We guard
                # against non-dict responses and non-list Items
                # fields. Note: Step A (_erasure_find_affected_files)
                # does NOT have these guards — it trusts the boto3
                # response shape. This function is stricter because
                # the external artifact sweep is a newer addition
                # with less field-tested call patterns. Both breaks
                # are logged at WARNING so ops sees them during an
                # actual shape-drift incident (the original F02
                # silent-break was the audit finding).
                if not isinstance(response, dict):
                    logger.warning(
                        "External erasure sweep aborted: DynamoDB "
                        "response is not a dict, got %s for "
                        "prefix=%s tenant=%s",
                        type(response).__name__, sk_prefix, tenant_id,
                    )
                    break
                items = response.get("Items", [])
                if not isinstance(items, list):
                    logger.warning(
                        "External erasure sweep aborted: 'Items' "
                        "field is not a list, got %s for prefix=%s "
                        "tenant=%s",
                        type(items).__name__, sk_prefix, tenant_id,
                    )
                    break
                for item in items:
                    try:
                        dynamo_store.table.delete_item(
                            Key={"PK": item["PK"], "SK": item["SK"]}
                        )
                        deleted += 1
                    except Exception as e:
                        logger.warning(
                            "Erasure external delete failed for %s: %s",
                            item.get("SK", "unknown"), e,
                        )
                        errors.append(
                            f"External delete {item.get('SK', 'unknown')}: {e}"
                        )
                last_key = response.get("LastEvaluatedKey")
                if not last_key:
                    break
                query_kwargs["ExclusiveStartKey"] = last_key
        except Exception as e:
            logger.error(
                "Erasure external sweep failed for prefix=%s tenant=%s: %s",
                sk_prefix, tenant_id, e, exc_info=True,
            )
            errors.append(f"External {sk_prefix} scan: {e}")
    return deleted, errors


# ============================================================
# SQS-triggered ingestion handler
# Ref: Whitepaper Section 4.1 ingestion flow, Phase 2 task list
# ============================================================

# T135 — Ingestion in-Lambda backoff retry schedule (design § 4.6).
# 4 acquisition attempts total: t=0, t=5, t=20, t=65. Sleep deltas between
# attempts are 5s, 15s, 45s (geometric base-3) = 65s total wait. Lambda
# max is 900s so even with full backoff we have 835s remaining for the
# actual ingestion work. The design's rationale: converts "lock acquired
# by a different writer that finishes within 65s" into a same-invocation
# acquire instead of an SQS round-trip. Long-running competing writers
# beyond 65s of contention still flow to SQS retry as before — DLQ catches
# genuinely stuck tenants. Sleeps live in a module-level tuple so tests
# can monkeypatch with [0, 0, 0] to make the retry-exhaustion path
# instant.
_INGESTION_LOCK_RETRY_SLEEPS_S: tuple = (5, 15, 45)


def _acquire_with_backoff(lock, tenant_id: str, request_id: str,
                          function_name: str, max_duration_s: int) -> bool:
    """Attempt lock acquisition with the design § 4.6 backoff schedule.

    Returns True on success, False after exhausting the backoff. The
    caller (Ingestion handler) raises UploadLockHeldException on False
    so SQS redelivers.

    Sleeps are taken between attempts (not before the first). This is
    the design-explicit "4 attempts with 3 sleeps" pattern from § 4.6.
    Test paths monkeypatch ``_INGESTION_LOCK_RETRY_SLEEPS_S`` to (0, 0, 0)
    to make retry-exhaustion runs instant.
    """
    for attempt_index in range(len(_INGESTION_LOCK_RETRY_SLEEPS_S) + 1):
        if lock.acquire(
            tenant_id=tenant_id,
            request_id=request_id,
            function_name=function_name,
            max_duration_s=max_duration_s,
        ):
            return True
        # No sleep after the LAST attempt — we're done budget-wise; the
        # caller raises immediately so SQS redelivers.
        if attempt_index < len(_INGESTION_LOCK_RETRY_SLEEPS_S):
            time.sleep(_INGESTION_LOCK_RETRY_SLEEPS_S[attempt_index])
    return False


def ingestion_handler(event, context):
    """
    SQS-triggered Lambda that ingests documents into ChromaDB.

    Event structure: SQS event containing S3 notification.
      event["Records"][0]["body"] is a JSON string containing:
        {"Records": [{"s3": {"bucket": {"name": "..."}, "object": {"key": "tenant_id/path/file.pdf"}}}]}

    Ref: Whitepaper Section 4.1, Phase 2.
    Handler string for Terraform: contract_agent.handler.ingestion_handler
    """
    tmp_path = None
    tenant_id = None
    object_key = None
    # T135: track whether the upload-lock has been acquired by THIS
    # invocation. Set to True after a successful acquire(); the finally
    # block uses this flag to gate release() so we never invoke release
    # for a lock we never acquired (which would log a spurious "release
    # on lock held by another holder" warning).
    lock_acquired = False
    request_id = getattr(context, "aws_request_id", "") if context else ""

    # PF-07: Validate SQS event structure before processing
    if not event.get("Records"):
        return {"statusCode": 400, "body": json.dumps({"error": "Missing SQS records"})}

    # WARNING: This handler processes only event["Records"][0]. If SQS delivers
    # a batch with >1 records, records at index 1+ are silently dropped and SQS
    # will NOT retry them (Lambda returned 200). This is safe because the Infra
    # spec sets reserved_concurrency=1 and SQS batch_size=1. If batch_size is
    # ever increased, this handler must be refactored to loop over all records.
    if len(event["Records"]) > 1:
        logger.warning("SQS delivered %d records but handler processes only 1. "
                        "Check Infra batch_size setting.", len(event["Records"]))

    try:
        # ---- Parse SQS → S3 event ----
        sqs_body = json.loads(event["Records"][0]["body"])
        s3_record = sqs_body["Records"][0]["s3"]
        bucket_name = s3_record["bucket"]["name"]
        object_key = s3_record["object"]["key"]

        # C-06: Validate bucket matches expected bucket to prevent IDOR
        # PF-08: Log detail at debug level, raise generic message
        if bucket_name != S3_BUCKET:
            logger.debug("Bucket mismatch: got %r, expected %r", bucket_name, S3_BUCKET)
            raise ValueError("S3 bucket mismatch")

        # ---- Extract and validate tenant_id from S3 key prefix ----
        # NOTE on tenant_id provenance for ingestion: unlike the Query
        # path (which reads tenant_id from the JWT authorizer context),
        # the SQS-triggered Ingestion path receives an S3 event and
        # extracts tenant_id from the S3 key prefix. The prefix was
        # written by the authenticated upload service at API-Gateway
        # entry; once in S3 it is IAM-protected (the Ingestion Lambda
        # has bucket-scoped read access, NOT cross-bucket). So
        # tenant_id provenance for Ingestion = "S3 key prefix, written
        # by an authenticated user, IAM-protected against tampering."
        # This is the design-intended provenance for the Ingestion path.
        parts = object_key.split("/")
        if len(parts) < 2:
            raise ValueError("S3 key has no tenant prefix")
        tenant_id = parts[0]
        if not _SAFE_ID_RE.match(tenant_id):
            raise ValueError("Invalid tenant_id in S3 key")

        filename = os.path.basename(object_key)

        # ---- T135 upload-lock acquire (design § 4.6) ----
        # Acquire the per-tenant writer lock BEFORE downloading from S3.
        # Acquiring early (as the design pseudocode does) means the
        # lock-failure path is fast — we don't waste the S3 download +
        # validation work if another writer is in flight. The in-Lambda
        # backoff retry (4 attempts, 65s total wait) per design § 4.6
        # covers transient contention within the Lambda's 900s budget;
        # exhaustion raises UploadLockHeldException so SQS redelivers.
        #
        # We pass MAX_DURATION_S_INGESTION (900s) so expires_at is set
        # at now + 900 + 60s grace = 960s — covers full Lambda max plus
        # the race-unreachability grace window from design § 2.3.
        upload_lock = get_upload_lock()
        if not _acquire_with_backoff(
            upload_lock,
            tenant_id=tenant_id,
            request_id=request_id,
            function_name="ingestion",
            max_duration_s=MAX_DURATION_S_INGESTION,
        ):
            # Exhausted the in-Lambda retry budget. Raise so SQS
            # event-source-mapping redelivers after visibility_timeout;
            # the redrive policy eventually routes to DLQ if redeliveries
            # also fail. SNS alerts on DLQ non-empty (Sprint 3 W10).
            logger.warning(
                "upload_lock_held for tenant after backoff exhaustion; "
                "raising for SQS retry"
            )
            raise UploadLockHeldException(
                "Tenant upload lock held by another writer"
            )
        lock_acquired = True

        # H-08: Use unique temp path to avoid collisions on concurrent invocations
        tmp_fd, tmp_path = tempfile.mkstemp(suffix=f"_{filename}")
        os.close(tmp_fd)  # Close fd — download_file opens it by name

        # ---- Download file from S3 ----
        _s3_client.download_file(
            bucket_name, object_key, tmp_path,
            ExtraArgs={"ExpectedBucketOwner": S3_BUCKET_OWNER},
        )

        # ---- Validate upload before ingestion (Phase 3 #75) ----
        # M-07: validate_upload imported at module level now
        validation = validate_upload(tmp_path)
        if not validation.valid:
            logger.warning("Upload rejected for tenant %s: %s (%s)",
                           tenant_id, hash_filename(filename), validation.reason)
            return {
                "statusCode": 400,
                "body": json.dumps({"error": validation.reason, "file": filename},
                                   ensure_ascii=False),
            }

        scan = scan_for_malware(tmp_path)
        if not scan.clean:
            logger.error("MALWARE DETECTED for tenant %s file %s: %s",
                         tenant_id, hash_filename(filename), scan.threat)
            return {
                "statusCode": 400,
                "body": json.dumps({"error": "File rejected by security scan", "file": filename},
                                   ensure_ascii=False),
            }

        # ---- Read ingestion metadata from S3 object metadata ----
        head = _s3_client.head_object(
            Bucket=bucket_name, Key=object_key,
            ExpectedBucketOwner=S3_BUCKET_OWNER,
        )
        s3_meta = head.get("Metadata", {})

        book_type = s3_meta.get("book_type", "")
        document_type = s3_meta.get("document_type", "")
        edition_year = s3_meta.get("edition_year", "")
        design_part = s3_meta.get("design_part", "")
        copyright_consent_ref = s3_meta.get("copyright_consent_ref", "")

        # H-03: safe int cast with fallback
        try:
            sensitivity_level = int(s3_meta.get("sensitivity_level", "0"))
        except (ValueError, TypeError):
            logger.warning("Invalid sensitivity_level in S3 metadata, defaulting to 0")
            sensitivity_level = 0

        ingestion_meta = {
            "book_type": book_type,
            "document_type": document_type,
            "edition_year": edition_year,
            "design_part": design_part,
            "copyright_consent_ref": copyright_consent_ref,
        }

        # ---- Build consent checker (ЗАПСП Чл.18, Whitepaper Section 20) ----
        dynamo_store = get_dynamo_store(DYNAMODB_TABLE)
        consent_checker = lambda specialty: _check_design_consent(dynamo_store, tenant_id, specialty)

        # ---- Build tenant-scoped PII store ----
        pii_store = TenantScopedPiiStore(get_pii_store(PII_TABLE), tenant_id)

        # ---- Run ingestion pipeline ----
        result = ingest_file(
            filepath=tmp_path,
            vector_store_path=CHROMADB_PATH,
            tenant_id=tenant_id,
            sensitivity_level=sensitivity_level,
            ingestion_meta=ingestion_meta,
            consent_checker=consent_checker,
            pii_store=pii_store,
        )

        logger.info("Ingestion complete for tenant %s file %s: %s",
                     tenant_id, hash_filename(filename), result.get("status"))

        return {"statusCode": 200, "body": json.dumps(result, ensure_ascii=False)}

    except UploadLockHeldException:
        # Lock-held-after-backoff is a deliberate raise that SQS picks
        # up to redeliver. Do NOT wrap in 500 — the exception type is
        # the signal to the SQS event-source-mapping. The finally block
        # below still runs (lock_acquired is False, so release is
        # skipped; only tmp_path cleanup fires).
        raise
    except botocore.exceptions.ClientError:
        # F01 (Pass-1 P0 correctness): SQS-Lambda event-source-mapping
        # interprets a returned status code (even 500) as SUCCESSFUL
        # invocation — the message is DELETED, never redelivered.
        # Returning {"statusCode": 500} from a ClientError path would
        # SILENTLY DROP the customer's upload on any transient
        # DynamoDB / S3 outage (throttling, access-denied propagation,
        # provisioned-throughput-exceeded, internal-server-error).
        #
        # Re-raising propagates the exception out of the Lambda runtime
        # — SQS sees failure → message becomes visible again per
        # visibility_timeout → redelivery. After redrive_policy's
        # maxReceiveCount exhaustion → DLQ. SNS alerts on DLQ non-empty
        # so the operator knows about genuinely stuck tenants.
        #
        # This catch covers every ClientError source downstream of the
        # outer try: DynamoDB acquire/release inside _acquire_with_backoff,
        # S3 download_file, S3 head_object, DynamoDB get_design_consent,
        # the PII / dynamo_store calls, and the audit-record append.
        # All transient AWS errors that should redeliver, NOT silently
        # drop. Design § 4.8 explicit contract: "Ingestion → fail-fast
        # (raise so SQS redelivers)".
        logger.exception(
            "Ingestion ClientError — re-raising for SQS redelivery; "
            "tenant=%s key_hash=%s",
            tenant_id, hash_filename(object_key) if object_key else "",
        )
        raise
    except Exception as e:
        # H-05: log full details server-side, return generic error to client
        logger.error("Ingestion failed for tenant %s key %s: %s",
                     tenant_id, hash_filename(object_key), e, exc_info=True)
        return {
            "statusCode": 500,
            "body": json.dumps({"error": "Ingestion failed"}, ensure_ascii=False),
        }
    finally:
        # ---- T135 upload-lock release (design § 4.6 + § 4.3) ----
        # The release MUST happen even on mid-flight exceptions (the
        # finally semantic). The conditional-release in upload_lock.py
        # § 4.3 defends against double-release races (TTL-expired holder
        # + new acquirer + late finally from us) — even if our request_id
        # no longer matches the lock holder, release() returns False
        # safely and we log the anomaly.
        #
        # We release ONLY if we successfully acquired (lock_acquired is
        # True). A failed acquire path (validation error, bucket
        # mismatch, malformed event) never set the flag, so we never
        # invoke release for a lock we never held — that would log a
        # spurious "held by another holder" warning.
        if lock_acquired and tenant_id is not None and request_id:
            try:
                get_upload_lock().release(tenant_id, request_id)
            except Exception as release_err:
                # Release failure is logged but never re-raised. The
                # primary error (if any) from the try-block already
                # propagated; a release error in cleanup must not
                # shadow it. The TTL grace (60s) sweeps the lock if
                # release fails entirely.
                logger.warning(
                    "Upload-lock release failed during ingestion cleanup: %s",
                    release_err,
                )
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                logger.warning("Failed to clean up temp file: %s", tmp_path)


# ============================================================
# GDPR Art.17 erasure handler
# Ref: Whitepaper Section 9 (Data Subject Erasure), Phase 5 #24
# ============================================================


def erasure_handler(event, context):
    """
    GDPR Art.17 right-to-erasure. Deletes all data for a data subject.

    API route: DELETE /gdpr/erase/{subject_id}

    Deletion ordering (same discipline as DEC-026 — data first, mappings last):
        Step A: find affected files from PII mappings
        Step B: delete ChromaDB chunks containing this subject
        Step C: delete S3 source documents
        Step C2 (DEC-046): delete external-search cache entries
                (SK begins_with "EXTCACHE#") and monthly budget
                counters (SK begins_with "EXTBUDGET#") for the tenant.
                Partial failures log and continue — matches the Step C
                error-handling discipline.
        Step D: delete PII mappings LAST (so lookup path survives until
                data is gone)
        Step E: append the erasure audit record

    PHASE 5 GAP: CloudWatch log scrubbing is NOT implemented here. The whitepaper
    erasure flow (Section 9) includes "scrub CloudWatch logs" but this requires
    logs:DeleteLogGroup/logs:DeleteLogStream IAM permissions and is operationally
    risky (deleting logs can mask incidents). Deferred to Phase 5 full erasure
    workflow with Step Functions.

    Event structure: API Gateway event with Lambda Authorizer context.
      event["pathParameters"]["subject_id"]
      event["requestContext"]["authorizer"]["tenant_id"]
      event["requestContext"]["authorizer"]["role"]

    Ref: Whitepaper Section 9, Phase 5 #24, DEC-046.
    Handler string for Terraform: contract_agent.handler.erasure_handler
    """
    # ---- Extract and validate subject_id ----
    try:
        subject_id = event.get("pathParameters", {}).get("subject_id", "")
    except (TypeError, AttributeError):
        return {"statusCode": 400, "body": json.dumps({"error": "Missing path parameters"})}

    if not subject_id or not _SAFE_ID_RE.match(subject_id):
        return {"statusCode": 400, "body": json.dumps({"error": "Invalid subject_id format"})}

    # ---- Extract auth context ----
    try:
        authorizer = event["requestContext"]["authorizer"]
        tenant_id = authorizer["tenant_id"]
        role = authorizer.get("role", "")
    except (KeyError, TypeError):
        logger.error("Missing or malformed authorizer context in erasure request")
        return {"statusCode": 403, "body": json.dumps({"error": "Unauthorized"})}

    # ---- RBAC check: only admin and tech_lead can perform erasure ----
    if role not in _ERASURE_ROLES:
        logger.warning("Erasure denied for role %s, tenant %s", role, tenant_id)
        return {"statusCode": 403, "body": json.dumps({"error": "Insufficient permissions for erasure"})}

    # ---- T135 upload-lock acquire (design § 4.7) ----
    # Erasure is the SECOND writer path (Ingestion is the first). The
    # SQLite write semantic is the same — chunks DELETED instead of
    # INSERTED — so the same lock primitive serializes Erasure against
    # both Ingestion AND any in-flight Query reads. Per design § 4.7,
    # there is NO in-Lambda backoff retry on the synchronous-API path:
    # we fail fast with 503 + Retry-After and let the admin client retry
    # with exponential backoff (Sprint 2 W7 frontend polish).
    #
    # MAX_DURATION_S_ERASURE = 300s (5 min) per design § 4.9. Erasure is
    # faster than Ingestion (just DELETE chunks vs embedding new ones),
    # so a shorter TTL means a crashed erasure unblocks queries faster.
    #
    # Fail-mode (design § 4.8): if acquire() raises ClientError (NOT the
    # conditional-check-failed case which acquire() returns False for),
    # we return 503 with error="lock_check_failed". The admin client
    # retries; if DynamoDB itself is down, the retry will fail too and
    # the admin escalates.
    request_id = getattr(context, "aws_request_id", "") if context else ""
    upload_lock = get_upload_lock()
    try:
        acquired = upload_lock.acquire(
            tenant_id=tenant_id,
            request_id=request_id,
            function_name="erasure",
            max_duration_s=MAX_DURATION_S_ERASURE,
        )
    except botocore.exceptions.ClientError:
        logger.exception("erasure_lock_acquire_failed")
        return _build_lock_503_response("lock_check_failed", tenant_id=tenant_id)
    if not acquired:
        # Lock is held by another writer (Ingestion or another Erasure
        # for the same tenant). Synchronous-API path: 503 + Retry-After
        # uniform with Query path (design § 8 O-13 — 503 in beta;
        # revisit 409 in Sprint 3 if pilot CISO feedback prefers it).
        return _build_lock_503_response(
            "upload_in_progress",
            estimated_release_s=MAX_DURATION_S_ERASURE,  # conservative bound
            tenant_id=tenant_id,
        )

    try:
        # ---- Cross-store erasure ----
        # H-04: Delete data FIRST (ChromaDB, S3), then mappings LAST.
        # If data deletion fails, PII mappings still exist and erasure can be retried.
        errors = []
        dynamo_store = get_dynamo_store(DYNAMODB_TABLE)
        pii_store = get_pii_store(PII_TABLE)

        # Step A: Find affected source files from PII mappings
        files_affected, step_a_errors = _erasure_find_affected_files(pii_store, tenant_id, subject_id)
        errors.extend(step_a_errors)

        # Step B: Delete ChromaDB chunks containing this subject
        chunks_deleted, step_b_errors = _erasure_delete_chromadb_chunks(tenant_id, subject_id)
        errors.extend(step_b_errors)

        # Step C: Delete S3 source documents
        s3_deleted, step_c_errors = _erasure_delete_s3_objects(tenant_id, files_affected)
        errors.extend(step_c_errors)

        # Step C2 (DEC-046): Delete external-search cache entries and
        # monthly budget counters. Partial failure is NOT fatal — log and
        # continue (matches Step C discipline).
        external_deleted, step_c2_errors = _erasure_delete_external_artifacts(
            dynamo_store, tenant_id
        )
        errors.extend(step_c2_errors)

        # Step D: Delete PII mappings LAST (H-04: preserve lookup path until data is gone)
        mappings_deleted = 0
        try:
            mappings_deleted = pii_store.delete_by_subject_ids(tenant_id, [subject_id])
        except Exception as e:
            logger.error("Erasure step D (PII delete) failed: %s", e, exc_info=True)
            errors.append(f"PII mapping deletion: {e}")

        # Step E: Audit the erasure (with HMAC tamper-evidence, matching
        # the pattern in compliance.build_audit_record / build_external_search_audit_record)
        try:
            # HMAC scope: deterministic JSON of the erasure's key identity fields.
            # A verifier re-derives the HMAC from (subject_id, tenant_id, action)
            # to confirm the record was written by the legitimate Lambda.
            _erasure_hmac_content = json.dumps({
                "subject_id": subject_id,
                "tenant_id": tenant_id,
                "action": "erasure",
            })
            dynamo_store.append_audit(tenant_id, "erasure", {
                "action": "gdpr_erasure",
                "subject_id": subject_id,
                "files_affected": files_affected,
                "mappings_deleted": mappings_deleted,
                "chunks_deleted": chunks_deleted,
                "s3_deleted": s3_deleted,
                "external_deleted": external_deleted,
                "errors": errors,
                "content_hmac": _hmac_content(_erasure_hmac_content),
                "hmac_key_version": AUDIT_HMAC_KEY_VERSION,
            })
        except Exception as e:
            logger.error("Erasure step E (audit) failed: %s", e, exc_info=True)
            errors.append(f"Audit record: {e}")

        # ---- Return result ----
        if (errors and mappings_deleted == 0 and chunks_deleted == 0
                and s3_deleted == 0 and external_deleted == 0):
            return {
                "statusCode": 500,
                "body": json.dumps({
                    "erased": False,
                    "subject_id": subject_id,
                    "errors": errors,
                }, ensure_ascii=False),
            }

        return {
            "statusCode": 200,
            "body": json.dumps({
                "erased": True,
                "subject_id": subject_id,
                "mappings_deleted": mappings_deleted,
                "chunks_deleted": chunks_deleted,
                "files_affected": files_affected,
                "s3_deleted": s3_deleted,
                "external_deleted": external_deleted,
                "errors": errors,
            }, ensure_ascii=False),
        }
    finally:
        # ---- T135 upload-lock release (design § 4.7 + § 4.3) ----
        # The release MUST happen even on mid-flight exceptions. The
        # conditional-release in upload_lock.py defends against double-
        # release races (TTL-expired holder + new acquirer + late finally
        # from us). request_id is empty only when context is None (test
        # paths); skip release in that case rather than logging spurious
        # "no holder" warnings.
        if request_id:
            try:
                upload_lock.release(tenant_id, request_id)
            except Exception as release_err:
                # Release failure is logged but never re-raised. The
                # erasure result (success / partial / 500) already
                # returned above; a release error in cleanup must not
                # rewrite the response. TTL grace (60s) sweeps the lock
                # if release fails entirely.
                logger.warning(
                    "Upload-lock release failed during erasure cleanup: %s",
                    release_err,
                )


if __name__ == "__main__":
    if RUNTIME == "lambda":
        print("Lambda mode — use lambda_handler()")
    else:
        run_local()
