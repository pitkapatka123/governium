import os
import re
import json
import logging
import tempfile
from datetime import date

import boto3

from contract_agent.config import (
    RUNTIME, DYNAMODB_TABLE, S3_BUCKET, S3_BUCKET_OWNER, PII_TABLE,
    CHROMADB_PATH, AWS_REGION, S3_CLIENT_CONFIG, today_iso,
    AUDIT_HMAC_KEY_VERSION, ENVIRONMENT,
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
        try:
            authorizer = event["requestContext"]["authorizer"]
            tenant_id = authorizer["tenant_id"]
        except (KeyError, TypeError):
            logger.error("Missing or malformed authorizer context in request")
            return {"statusCode": 403, "body": json.dumps({"error": "Unauthorized"})}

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
# Dev-only tenant teardown backdoor
# ------------------------------------------------------------
# Enables full cleanup of synthetic test tenants (e.g. smoketest)
# whose residue cannot be dropped via the GDPR Art.17 subject-
# scoped erasure path — that path filters ChromaDB chunks by
# subject PII entities and cannot drop entire collections, nor
# does it touch session/audit/consent rows that have no
# PII-mapping linkage.
#
# This path is NOT wired to any API Gateway route. It is
# triggered by direct Lambda invoke with the payload shape
# {"action": "tenant_teardown", "tenant_id": "<id>"}. The
# erasure_handler dispatches to _tenant_teardown when it sees
# this shape.
#
# Guards:
#   1. config.ENVIRONMENT must be "dev" or "staging". Prod
#      aborts with 403 before any destructive call fires.
#   2. tenant_id must match _SAFE_ID_RE (same regex used for
#      session/tenant IDs elsewhere).
#
# Deletion order mirrors DEC-025 / DEC-046 erasure discipline —
# data first, mappings last, then audit:
#   1. ChromaDB collections (all 7 sensitivity levels 0..6)
#   2. S3 objects under {tenant_id}/ prefix (bulk delete)
#   3. PII mapping rows (PK=TENANT#{id}, SK=PII#*)
#   4. Tenant-data rows (PK=TENANT#{id}, any SK — sessions,
#      audits, config, consent, EXTCACHE#, EXTBUDGET#)
#   5. HMAC-signed teardown audit record written AFTER the
#      tenant-data sweep. This record intentionally survives in
#      the tenant-data table under a fresh PK=TENANT#{id},
#      SK=AUDIT#...#... — the sweep in step 4 ran to
#      completion BEFORE the audit row is created, so the
#      audit row records the state that was left behind and
#      can itself be cleaned up by a subsequent teardown.
# ============================================================


def _teardown_delete_chromadb_collections(tenant_id):
    """Step 1: Drop all 7 ChromaDB collections for a tenant.

    Returns ``(deleted_count, errors)``. Each collection that is
    missing counts as 0 deleted (expected — not every tenant
    has chunks at every sensitivity level); collection-delete
    failures are captured in ``errors`` but do not halt the
    sweep.
    """
    deleted = 0
    errors = []
    try:
        chroma_client = _get_chromadb_client(CHROMADB_PATH)
    except Exception as e:
        logger.error(
            "TEARDOWN tenant=%s env=%s: ChromaDB client init failed: %s",
            tenant_id, ENVIRONMENT, e, exc_info=True,
        )
        errors.append(f"ChromaDB client init: {e}")
        return deleted, errors

    for level in range(MAX_SENSITIVITY_LEVEL):
        collection_name = f"tenant_{tenant_id}_level_{level}"
        try:
            chroma_client.delete_collection(name=collection_name)
            deleted += 1
            logger.warning(
                "TEARDOWN tenant=%s env=%s: deleted ChromaDB collection %s",
                tenant_id, ENVIRONMENT, collection_name,
            )
        except Exception as e:
            # Expected miss when the tenant never ingested at
            # this sensitivity level. chromadb raises for a
            # missing collection — we log at debug to keep
            # CloudWatch signal-to-noise high for real failures
            # but still capture unknown errors in `errors`.
            msg = str(e).lower()
            if "does not exist" in msg or "not found" in msg:
                logger.debug(
                    "TEARDOWN tenant=%s env=%s: collection %s absent (ok)",
                    tenant_id, ENVIRONMENT, collection_name,
                )
                continue
            logger.warning(
                "TEARDOWN tenant=%s env=%s: delete_collection %s failed: %s",
                tenant_id, ENVIRONMENT, collection_name, e,
            )
            errors.append(f"ChromaDB {collection_name}: {e}")
    return deleted, errors


def _teardown_delete_s3_objects(tenant_id):
    """Step 2: Bulk-delete every S3 object under ``{tenant_id}/``.

    Uses list_objects_v2 pagination + delete_objects in batches
    of up to 1000 (the S3 API max). Returns ``(deleted_count,
    errors)``. Partial failures are captured in ``errors`` and
    do not halt the sweep.
    """
    deleted = 0
    errors = []
    prefix = f"{tenant_id}/"
    continuation = None
    max_pages = 100
    page = 0
    try:
        while True:
            page += 1
            if page > max_pages:
                logger.error(
                    "TEARDOWN tenant=%s env=%s: S3 sweep exceeded %d pages",
                    tenant_id, ENVIRONMENT, max_pages,
                )
                errors.append(f"S3 scan incomplete: exceeded {max_pages} page limit")
                break
            list_kwargs = {
                "Bucket": S3_BUCKET,
                "Prefix": prefix,
                "ExpectedBucketOwner": S3_BUCKET_OWNER,
            }
            if continuation:
                list_kwargs["ContinuationToken"] = continuation
            response = _s3_client.list_objects_v2(**list_kwargs)
            contents = response.get("Contents", []) or []
            if not contents:
                break
            # Batch in groups of up to 1000 (S3 DeleteObjects max).
            for i in range(0, len(contents), 1000):
                batch = contents[i:i + 1000]
                try:
                    del_response = _s3_client.delete_objects(
                        Bucket=S3_BUCKET,
                        Delete={
                            "Objects": [{"Key": obj["Key"]} for obj in batch],
                            "Quiet": True,
                        },
                        ExpectedBucketOwner=S3_BUCKET_OWNER,
                    )
                    # In Quiet=True mode, only errors are returned.
                    errors_reported = del_response.get("Errors", []) or []
                    deleted += len(batch) - len(errors_reported)
                    for err in errors_reported:
                        logger.warning(
                            "TEARDOWN tenant=%s env=%s: S3 delete failed for "
                            "key_hash=%s code=%s msg=%s",
                            tenant_id, ENVIRONMENT,
                            hash_filename(err.get("Key", "")),
                            err.get("Code", ""), err.get("Message", ""),
                        )
                        errors.append(
                            f"S3 delete {err.get('Code', 'unknown')}: "
                            f"{err.get('Message', '')}"
                        )
                except Exception as e:
                    logger.warning(
                        "TEARDOWN tenant=%s env=%s: S3 bulk-delete batch "
                        "failed (size=%d): %s",
                        tenant_id, ENVIRONMENT, len(batch), e,
                    )
                    errors.append(f"S3 delete_objects batch: {e}")
            if not response.get("IsTruncated"):
                break
            continuation = response.get("NextContinuationToken")
            if not continuation:
                break
    except Exception as e:
        logger.error(
            "TEARDOWN tenant=%s env=%s: S3 list_objects_v2 failed: %s",
            tenant_id, ENVIRONMENT, e, exc_info=True,
        )
        errors.append(f"S3 list_objects_v2: {e}")
    return deleted, errors


def _teardown_delete_pii_mappings(pii_store, tenant_id):
    """Step 3: Delete every PII mapping row for the tenant.

    Matches DynamoPiiStore PK/SK convention: PK=TENANT#{id},
    SK=PII#*. Paginated; bulk-deletes individually (DynamoDB
    DeleteItem, not BatchWriteItem, to keep partial-failure
    semantics simple and stay inside Quiet-table permissions).
    Returns ``(deleted_count, errors)``.
    """
    from boto3.dynamodb.conditions import Key

    deleted = 0
    errors = []
    query_kwargs = {
        "KeyConditionExpression": (
            Key("PK").eq(f"TENANT#{tenant_id}")
            & Key("SK").begins_with("PII#")
        ),
        "ProjectionExpression": "PK, SK",
    }
    max_pages = 1000
    page = 0
    try:
        while True:
            page += 1
            if page > max_pages:
                logger.error(
                    "TEARDOWN tenant=%s env=%s: PII sweep exceeded %d pages",
                    tenant_id, ENVIRONMENT, max_pages,
                )
                errors.append(
                    f"PII scan incomplete: exceeded {max_pages} page limit"
                )
                break
            response = pii_store.table.query(**query_kwargs)
            if not isinstance(response, dict):
                logger.warning(
                    "TEARDOWN tenant=%s env=%s: PII query returned "
                    "non-dict %s",
                    tenant_id, ENVIRONMENT, type(response).__name__,
                )
                break
            items = response.get("Items", [])
            if not isinstance(items, list):
                logger.warning(
                    "TEARDOWN tenant=%s env=%s: PII 'Items' is not a "
                    "list, got %s",
                    tenant_id, ENVIRONMENT, type(items).__name__,
                )
                break
            for item in items:
                try:
                    pii_store.table.delete_item(
                        Key={"PK": item["PK"], "SK": item["SK"]}
                    )
                    deleted += 1
                except Exception as e:
                    logger.warning(
                        "TEARDOWN tenant=%s env=%s: PII delete failed "
                        "for SK=%s: %s",
                        tenant_id, ENVIRONMENT,
                        item.get("SK", "unknown"), e,
                    )
                    errors.append(f"PII delete {item.get('SK', 'unknown')}: {e}")
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            query_kwargs["ExclusiveStartKey"] = last_key
    except Exception as e:
        logger.error(
            "TEARDOWN tenant=%s env=%s: PII sweep failed: %s",
            tenant_id, ENVIRONMENT, e, exc_info=True,
        )
        errors.append(f"PII scan: {e}")
    return deleted, errors


def _teardown_delete_tenant_data(dynamo_store, tenant_id):
    """Step 4: Delete every tenant-data row.

    Catches sessions, audits, config, consent records, external
    cache (DEC-042 EXTCACHE#), and external budget counters
    (DEC-046 EXTBUDGET#). PK=TENANT#{id}, any SK.

    Returns ``(deleted_count, errors)``. Paginated; same shape
    guards as the existing Step C2 erasure sweep.
    """
    from boto3.dynamodb.conditions import Key

    deleted = 0
    errors = []
    query_kwargs = {
        "KeyConditionExpression": Key("PK").eq(f"TENANT#{tenant_id}"),
        "ProjectionExpression": "PK, SK",
    }
    max_pages = 1000
    page = 0
    try:
        while True:
            page += 1
            if page > max_pages:
                logger.error(
                    "TEARDOWN tenant=%s env=%s: tenant-data sweep "
                    "exceeded %d pages",
                    tenant_id, ENVIRONMENT, max_pages,
                )
                errors.append(
                    f"Tenant data scan incomplete: exceeded "
                    f"{max_pages} page limit"
                )
                break
            response = dynamo_store.table.query(**query_kwargs)
            if not isinstance(response, dict):
                logger.warning(
                    "TEARDOWN tenant=%s env=%s: tenant-data query "
                    "returned non-dict %s",
                    tenant_id, ENVIRONMENT, type(response).__name__,
                )
                break
            items = response.get("Items", [])
            if not isinstance(items, list):
                logger.warning(
                    "TEARDOWN tenant=%s env=%s: tenant-data 'Items' "
                    "is not a list, got %s",
                    tenant_id, ENVIRONMENT, type(items).__name__,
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
                        "TEARDOWN tenant=%s env=%s: tenant-data delete "
                        "failed for SK=%s: %s",
                        tenant_id, ENVIRONMENT,
                        item.get("SK", "unknown"), e,
                    )
                    errors.append(
                        f"Tenant-data delete {item.get('SK', 'unknown')}: {e}"
                    )
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            query_kwargs["ExclusiveStartKey"] = last_key
    except Exception as e:
        logger.error(
            "TEARDOWN tenant=%s env=%s: tenant-data sweep failed: %s",
            tenant_id, ENVIRONMENT, e, exc_info=True,
        )
        errors.append(f"Tenant-data scan: {e}")
    return deleted, errors


def _tenant_teardown(event, context):
    """Dev-only tenant-scoped teardown. NOT a GDPR Art.17 path.

    See the docstring block above this function group for the
    full rationale, guards, and deletion ordering.

    Returns an API-Gateway-shaped response with 403 (prod),
    400 (bad tenant_id), or 200 (teardown ran; check `errors`
    for partial failures). Never raises to the caller.
    """
    # ---- Guard 1 (load-bearing): environment gate ----
    # This is the single most important line in the function.
    # If it is removed or softened, prod direct-invoke can drop
    # an entire tenant's data in one call. Pinned by
    # test_tenant_teardown_prod_returns_403.
    if ENVIRONMENT not in ("dev", "staging"):
        logger.warning(
            "TEARDOWN REJECTED env=%s: tenant_teardown disabled outside "
            "dev/staging",
            ENVIRONMENT,
        )
        return {
            "statusCode": 403,
            "body": json.dumps({
                "error": "tenant_teardown disabled outside dev/staging",
                "environment": ENVIRONMENT,
            }),
        }

    # ---- Guard 2: tenant_id validation ----
    tenant_id = event.get("tenant_id", "") if isinstance(event, dict) else ""
    if not tenant_id or not _SAFE_ID_RE.match(tenant_id):
        logger.warning(
            "TEARDOWN REJECTED env=%s: invalid tenant_id (len=%d)",
            ENVIRONMENT, len(tenant_id or ""),
        )
        return {
            "statusCode": 400,
            "body": json.dumps({
                "error": "Invalid tenant_id format",
                "environment": ENVIRONMENT,
            }),
        }

    logger.warning(
        "TEARDOWN START env=%s tenant=%s: destructive dev-only teardown "
        "initiated",
        ENVIRONMENT, tenant_id,
    )

    all_errors = []

    # ---- Step 1: ChromaDB collections ----
    chroma_deleted, chroma_errors = _teardown_delete_chromadb_collections(tenant_id)
    all_errors.extend(chroma_errors)

    # ---- Step 2: S3 objects ----
    s3_deleted, s3_errors = _teardown_delete_s3_objects(tenant_id)
    all_errors.extend(s3_errors)

    # ---- Step 3: PII mappings (DEC-025 data-first, mappings-last) ----
    # PII store is a SEPARATE DynamoDB table. The audit record
    # in step 5 lives on the tenant-data store so the two
    # stores are addressed independently.
    pii_store = get_pii_store(PII_TABLE)
    pii_deleted, pii_errors = _teardown_delete_pii_mappings(pii_store, tenant_id)
    all_errors.extend(pii_errors)

    # ---- Step 4: Tenant-data rows (sessions, audits, config, etc.) ----
    dynamo_store = get_dynamo_store(DYNAMODB_TABLE)
    tenant_data_deleted, tenant_data_errors = _teardown_delete_tenant_data(
        dynamo_store, tenant_id,
    )
    all_errors.extend(tenant_data_errors)

    # ---- Step 5: Audit record (AFTER tenant-data sweep) ----
    # Must run after step 4 — otherwise the sweep would delete
    # the audit row we just wrote. This row records the
    # teardown event itself; it will be cleaned up by a
    # subsequent teardown if needed. HMAC-signed per DEC-034.
    audit_record_id = ""
    try:
        teardown_summary = json.dumps({
            "action": "tenant_teardown",
            "tenant_id": tenant_id,
            "environment": ENVIRONMENT,
            "collections_deleted": chroma_deleted,
            "s3_objects_deleted": s3_deleted,
            "pii_mappings_deleted": pii_deleted,
            "tenant_data_deleted": tenant_data_deleted,
            "error_count": len(all_errors),
        }, ensure_ascii=False)
        audit_record_id = f"teardown#{today_iso()}#{tenant_id}"
        dynamo_store.append_audit(tenant_id, "teardown", {
            "action": "tenant_teardown",
            "environment": ENVIRONMENT,
            "collections_deleted": chroma_deleted,
            "s3_objects_deleted": s3_deleted,
            "pii_mappings_deleted": pii_deleted,
            "tenant_data_deleted": tenant_data_deleted,
            "errors": all_errors,
            "content_hmac": _hmac_content(teardown_summary),
            "hmac_key_version": AUDIT_HMAC_KEY_VERSION,
        })
    except Exception as e:
        logger.error(
            "TEARDOWN tenant=%s env=%s: step 5 (audit) failed: %s",
            tenant_id, ENVIRONMENT, e, exc_info=True,
        )
        all_errors.append(f"Audit record: {e}")

    logger.warning(
        "TEARDOWN COMPLETE env=%s tenant=%s: collections=%d s3=%d "
        "pii_mappings=%d tenant_data=%d errors=%d",
        ENVIRONMENT, tenant_id,
        chroma_deleted, s3_deleted, pii_deleted, tenant_data_deleted,
        len(all_errors),
    )

    return {
        "statusCode": 200,
        "body": json.dumps({
            "tenant_id": tenant_id,
            "environment": ENVIRONMENT,
            "collections_deleted": chroma_deleted,
            "s3_objects_deleted": s3_deleted,
            "pii_mappings_deleted": pii_deleted,
            "tenant_data_deleted": tenant_data_deleted,
            "errors": all_errors,
            "audit_record_id": audit_record_id,
        }, ensure_ascii=False),
    }


# ============================================================
# SQS-triggered ingestion handler
# Ref: Whitepaper Section 4.1 ingestion flow, Phase 2 task list
# ============================================================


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
        parts = object_key.split("/")
        if len(parts) < 2:
            raise ValueError("S3 key has no tenant prefix")
        tenant_id = parts[0]
        if not _SAFE_ID_RE.match(tenant_id):
            raise ValueError("Invalid tenant_id in S3 key")

        filename = os.path.basename(object_key)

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

    except Exception as e:
        # H-05: log full details server-side, return generic error to client
        logger.error("Ingestion failed for tenant %s key %s: %s",
                     tenant_id, hash_filename(object_key), e, exc_info=True)
        return {
            "statusCode": 500,
            "body": json.dumps({"error": "Ingestion failed"}, ensure_ascii=False),
        }
    finally:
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
    # ---- Dev-only tenant teardown backdoor ----
    # If the event carries {"action": "tenant_teardown",
    # "tenant_id": "..."}, delegate to the tenant-scoped teardown
    # helper. This path is NOT wired to any API Gateway route —
    # direct-invoke-only, and gated to dev/staging environments
    # inside _tenant_teardown itself. Ref: doc block above
    # _teardown_delete_chromadb_collections.
    if isinstance(event, dict) and event.get("action") == "tenant_teardown":
        return _tenant_teardown(event, context)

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


if __name__ == "__main__":
    if RUNTIME == "lambda":
        print("Lambda mode — use lambda_handler()")
    else:
        run_local()
