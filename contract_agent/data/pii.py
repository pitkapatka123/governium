# ============================================================
# PII Detection & Pseudonymization Pipeline
# Ref: Whitepaper Phase 2 task #19,42 (compliance items)
#
# Uses spaCy NER to detect personal names, УНИК numbers,
# signatures, phone numbers in BG/EN text. Replaces with UUIDs.
# Stores UUID→original mapping in a separate store (local JSON
# or DynamoDB) for GDPR Art.17 erasure.
#
# Graceful fallback: if spaCy models are not installed, logs a
# warning and returns text unchanged. This prevents ingestion
# from failing on dev machines without spaCy models.
# ============================================================

import re
import json
import uuid
import os
import logging
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

# ---- Custom entity patterns (supplement spaCy NER) ----
# These catch domain-specific PII that spaCy's general models miss.

# Bulgarian УНИК (personal ID number) — 10 digits
_UNIK_RE = re.compile(r'\b\d{10}\b')

# Phone numbers (BG format: +359, 0888, etc.)
_PHONE_RE = re.compile(r'(?:\+359|0)\s*\d[\d\s\-]{6,12}\d')

# Email addresses
_EMAIL_RE = re.compile(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}')

# Signature patterns (common in notices/letters) -- multilingual
_SIGNATURE_RE = re.compile(
    r'(?:подпис|signature|signed by|от името на|for and on behalf of'
    r'|توقيع|签名|签署|서명)'
    r'\s*[:\-—]?\s*([A-ZА-Яa-zа-я\u0600-\u06FF\u4E00-\u9FFF\uAC00-\uD7AF]+'
    r'(?:\s+[A-ZА-Яa-zа-я\u0600-\u06FF\u4E00-\u9FFF\uAC00-\uD7AF]+){0,3})',
    re.IGNORECASE | re.UNICODE,
)

# International phone numbers (any country with + prefix)
_INTL_PHONE_RE = re.compile(r'(?:\+|00)\d{1,3}[\s\-]?\d[\d\s\-]{6,14}\d')

# Chinese National ID (18 digits, last can be X)
_CN_ID_RE = re.compile(r'\b\d{17}[\dXx]\b')

# UAE Emirates ID (784-YYYY-NNNNNNN-N)
_UAE_ID_RE = re.compile(r'\b784-\d{4}-\d{7}-\d\b')

# UK National Insurance Number
_UK_NI_RE = re.compile(r'\b[A-CEGHJ-PR-TW-Z]{2}\d{6}[A-D]\b')


def _load_spacy_model(lang="en"):
    """Load spaCy model. Returns None if not installed.

    S03-SEC fix: uses en_core_web_sm for ALL languages because
    bg_core_news_sm does not exist (confirmed 404 on all versions,
    see DEC-059). The previous else branch hardcoded bg_core_news_sm
    for all non-EN languages, which caused AR/ZH to skip the EN
    fallback path entirely.
    """
    try:
        import spacy
        # Only en_core_web_sm is installed; bg_core_news_sm does not
        # exist (DEC-059). Use English model for all languages --
        # non-English NER is handled by Sonnet LLM calls (DEC-059).
        model_name = "en_core_web_sm"
        try:
            return spacy.load(model_name)
        except OSError:
            logger.warning("spaCy model '%s' not installed. Run: python -m spacy download %s",
                           model_name, model_name)
            return None
    except ImportError:
        logger.warning("spaCy not installed. PII detection disabled.")
        return None


# Cache loaded models at module level (like API key caching in config.py)
_models = {}


def _get_model(lang="en"):
    if lang not in _models:
        _models[lang] = _load_spacy_model(lang)
    return _models[lang]


def detect_pii(text, lang="en"):
    """
    Detect PII entities in text using spaCy NER + custom patterns.

    Returns list of dicts: [{"text": "John Doe", "label": "PERSON", "start": 10, "end": 18}]

    Labels:
      PERSON — personal names (spaCy NER)
      UNIK — Bulgarian personal ID number (regex)
      PHONE — phone numbers (regex)
      EMAIL — email addresses (regex)
      SIGNATURE — names after signature blocks (regex)
    """
    entities = []

    # spaCy NER (if available)
    nlp = _get_model(lang)
    if nlp:
        doc = nlp(text)
        for ent in doc.ents:
            if ent.label_ in ("PERSON", "PER", "ORG"):
                # Only capture PERSON entities as PII.
                # ORG entities are NOT PII in GDPR sense, but we track
                # them separately for pseudonymization of designer names
                # per ЗУТ Чл.162 prompt rules.
                if ent.label_ in ("PERSON", "PER"):
                    entities.append({
                        "text": ent.text,
                        "label": "PERSON",
                        "start": ent.start_char,
                        "end": ent.end_char,
                    })

    # Custom patterns
    for match in _UNIK_RE.finditer(text):
        entities.append({
            "text": match.group(),
            "label": "UNIK",
            "start": match.start(),
            "end": match.end(),
        })

    for match in _PHONE_RE.finditer(text):
        entities.append({
            "text": match.group(),
            "label": "PHONE",
            "start": match.start(),
            "end": match.end(),
        })

    for match in _EMAIL_RE.finditer(text):
        entities.append({
            "text": match.group(),
            "label": "EMAIL",
            "start": match.start(),
            "end": match.end(),
        })

    for match in _SIGNATURE_RE.finditer(text):
        if match.group(1):
            entities.append({
                "text": match.group(1),
                "label": "SIGNATURE",
                "start": match.start(1),
                "end": match.end(1),
            })

    # International phone numbers (covers countries beyond BG)
    for match in _INTL_PHONE_RE.finditer(text):
        entities.append({
            "text": match.group(),
            "label": "PHONE",
            "start": match.start(),
            "end": match.end(),
        })

    # Chinese National ID (18-digit, last can be X)
    for match in _CN_ID_RE.finditer(text):
        entities.append({
            "text": match.group(),
            "label": "NATIONAL_ID",
            "start": match.start(),
            "end": match.end(),
        })

    # UAE Emirates ID
    for match in _UAE_ID_RE.finditer(text):
        entities.append({
            "text": match.group(),
            "label": "NATIONAL_ID",
            "start": match.start(),
            "end": match.end(),
        })

    # UK National Insurance Number
    for match in _UK_NI_RE.finditer(text):
        entities.append({
            "text": match.group(),
            "label": "NATIONAL_ID",
            "start": match.start(),
            "end": match.end(),
        })

    # Deduplicate overlapping entities (keep longest)
    entities.sort(key=lambda e: (e["start"], -(e["end"] - e["start"])))
    deduped = []
    last_end = -1
    for ent in entities:
        if ent["start"] >= last_end:
            deduped.append(ent)
            last_end = ent["end"]

    return deduped


def pseudonymize(text, entities):
    """
    Replace PII entities with UUIDs.

    Returns (cleaned_text, mapping) where mapping is:
    [{"uuid": "abc-123", "original": "John Doe", "label": "PERSON"}]
    """
    if not entities:
        return text, []

    mapping = []
    # Process from end to start to preserve character positions
    for ent in sorted(entities, key=lambda e: e["start"], reverse=True):
        pii_uuid = str(uuid.uuid4())[:8]  # Short UUID for readability
        placeholder = f"[{ent['label']}_{pii_uuid}]"
        text = text[:ent["start"]] + placeholder + text[ent["end"]:]
        mapping.append({
            "uuid": pii_uuid,
            "original": ent["text"],
            "label": ent["label"],
        })

    return text, mapping


def detect_language(text):
    """
    Detect the dominant script in text via Unicode code point ranges.
    Returns a language code: "bg", "ar", "zh", or "en" (default).

    Priority order: Cyrillic > Arabic > CJK > Latin (default).
    Threshold: >30% of non-whitespace characters in a script range.
    """
    if not text:
        return "en"
    # Count non-whitespace characters and per-script hits
    non_ws = 0
    cyrillic = 0
    arabic = 0
    cjk = 0
    for c in text:
        if c.isspace():
            continue
        non_ws += 1
        cp = ord(c)
        if 0x0400 <= cp <= 0x04FF:
            cyrillic += 1
        elif (0x0600 <= cp <= 0x06FF
              or 0x0750 <= cp <= 0x077F
              or 0xFB50 <= cp <= 0xFDFF):
            arabic += 1
        elif (0x4E00 <= cp <= 0x9FFF
              or 0x3400 <= cp <= 0x4DBF
              or 0xF900 <= cp <= 0xFAFF):
            cjk += 1
    if non_ws == 0:
        return "en"
    threshold = 0.3
    # Check most-specific script first (priority order)
    if cyrillic / non_ws > threshold:
        return "bg"
    if arabic / non_ws > threshold:
        return "ar"
    if cjk / non_ws > threshold:
        return "zh"
    return "en"


# ============================================================
# PII Mapping Stores
# ============================================================


class LocalPiiStore:
    """JSON file storage for PII mappings (local development)."""

    def __init__(self, base_path=None):
        if base_path is None:
            base_path = os.path.join(os.path.dirname(__file__), "..", "..", "local_data")
        self.base_path = base_path
        os.makedirs(base_path, exist_ok=True)

    def save_mappings(self, source_file, mappings):
        """Save PII mappings for an ingested file."""
        if not mappings:
            return
        filepath = os.path.join(self.base_path, f"pii_{source_file}.json")
        data = {
            "source": source_file,
            "created": datetime.now(timezone.utc).isoformat(),
            "mappings": mappings,
        }
        # Write with restricted permissions (M-05: PII data at rest)
        fd = os.open(filepath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def get_mappings(self, source_file):
        """Load PII mappings for a file."""
        filepath = os.path.join(self.base_path, f"pii_{source_file}.json")
        if not os.path.exists(filepath):
            return []
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("mappings", [])

    def get_subject_ids(self, source_file):
        """Get unique data subject IDs (UUIDs) for GDPR tracking."""
        mappings = self.get_mappings(source_file)
        return list({m["uuid"] for m in mappings if m.get("label") == "PERSON"})

    def delete_by_subject_ids(self, subject_uuids: list) -> int:
        """
        Delete PII mappings matching any of the given subject UUIDs.
        Scans all pii_*.json files, removes matching entries.
        Returns count of deleted mappings. GDPR Art.17.
        """
        deleted = 0
        uuid_set = set(subject_uuids)
        for fname in os.listdir(self.base_path):
            if not fname.startswith("pii_") or not fname.endswith(".json"):
                continue
            filepath = os.path.join(self.base_path, fname)
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            original = data.get("mappings", [])
            filtered = [m for m in original if m.get("uuid") not in uuid_set]
            removed = len(original) - len(filtered)
            if removed > 0:
                deleted += removed
                if filtered:
                    data["mappings"] = filtered
                    with open(filepath, "w", encoding="utf-8") as f:
                        json.dump(data, f, ensure_ascii=False, indent=2)
                else:
                    os.remove(filepath)
        return deleted

    def delete_file_mappings(self, source_file) -> bool:
        """Delete all PII mappings for a source file. Returns True if file existed."""
        filepath = os.path.join(self.base_path, f"pii_{source_file}.json")
        if os.path.exists(filepath):
            os.remove(filepath)
            return True
        return False


class DynamoPiiStore:
    """DynamoDB storage for PII mappings (production Lambda runtime).

    Uses a SEPARATE table from tenant-data (least-privilege: only
    the Erasure Lambda and authorized admin can read PII mappings).
    """

    def __init__(self, table_name, dynamodb_resource=None):
        if dynamodb_resource is None:
            import boto3
            from ..config import AWS_REGION
            dynamodb_resource = boto3.resource("dynamodb", region_name=AWS_REGION)
        self._table_name = table_name
        self.table = dynamodb_resource.Table(table_name)

    def save_mappings(self, source_file, mappings, tenant_id=""):
        """Save PII mappings. PK=TENANT#{tenant_id}, SK=PII#{source_file}"""
        if not mappings:
            return
        now = datetime.now(timezone.utc)
        self.table.put_item(Item={
            "PK": f"TENANT#{tenant_id}",
            "SK": f"PII#{source_file}",
            "source": source_file,
            "mappings": json.dumps(mappings, ensure_ascii=False),
            "created": now.isoformat(),
        })

    def get_mappings(self, source_file, tenant_id=""):
        """Load PII mappings for a file."""
        try:
            response = self.table.get_item(Key={
                "PK": f"TENANT#{tenant_id}",
                "SK": f"PII#{source_file}",
            })
            item = response.get("Item")
            if item is None:
                return []
            return json.loads(item.get("mappings", "[]"))
        except Exception as e:
            logger.warning("Failed to load PII mappings for %s: %s", source_file, e)
            return []

    def get_subject_ids(self, source_file, tenant_id=""):
        """Get unique data subject IDs for GDPR tracking."""
        mappings = self.get_mappings(source_file, tenant_id)
        return list({m["uuid"] for m in mappings if m.get("label") == "PERSON"})

    def delete_by_subject_ids(self, tenant_id, subject_uuids: list) -> int:
        """
        Delete PII mappings matching subject UUIDs across all files for a tenant.
        Scans PII# items, removes matching entries. GDPR Art.17.
        Returns count of deleted mappings.

        R3-01: Paginated — handles tenants with >1MB of PII records.
        """
        from boto3.dynamodb.conditions import Key

        deleted = 0
        uuid_set = set(subject_uuids)
        query_kwargs = {
            "KeyConditionExpression": (
                Key("PK").eq(f"TENANT#{tenant_id}")
                & Key("SK").begins_with("PII#")
            ),
        }
        while True:
            response = self.table.query(**query_kwargs)
            for item in response.get("Items", []):
                mappings = json.loads(item.get("mappings", "[]"))
                filtered = [m for m in mappings if m.get("uuid") not in uuid_set]
                removed = len(mappings) - len(filtered)
                if removed > 0:
                    deleted += removed
                    if filtered:
                        # Construct clean item — never re-put retrieved item directly
                        self.table.put_item(Item={
                            "PK": item["PK"],
                            "SK": item["SK"],
                            "source": item.get("source", ""),
                            "mappings": json.dumps(filtered, ensure_ascii=False),
                            "created": item.get("created", ""),
                        })
                    else:
                        self.table.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            query_kwargs["ExclusiveStartKey"] = last_key
        return deleted

    def delete_file_mappings(self, source_file, tenant_id="") -> bool:
        """Delete all PII mappings for a source file. Returns True if item existed."""
        try:
            response = self.table.delete_item(
                Key={"PK": f"TENANT#{tenant_id}", "SK": f"PII#{source_file}"},
                ReturnValues="ALL_OLD",
            )
            return "Attributes" in response
        except Exception as e:
            logger.warning("Failed to delete PII mappings for %s: %s", source_file, e)
            return False


# ============================================================
# Module-level lazy singleton (P02 fix — same pattern as
# dynamo_store.get_dynamo_store)
#
# Lambda containers are reused across invocations. Creating a new
# DynamoPiiStore (and its underlying boto3 resource + Table handle)
# on every invocation wastes cold-start time. A module-level
# singleton is the correct pattern: one boto3 resource per container
# lifetime.
#
# Tests can override the singleton via _reset_pii_store_singleton()
# or by passing dynamodb_resource directly to DynamoPiiStore() for
# moto-backed tests.
# ============================================================

_pii_store_singleton: DynamoPiiStore | None = None


def get_pii_store(table_name: str | None = None) -> DynamoPiiStore:
    """Return the module-level DynamoPiiStore singleton.

    On first call, instantiates with ``table_name`` (which MUST be
    provided). Subsequent calls return the cached instance.

    For tests that need a fresh instance or a different table name,
    call ``_reset_pii_store_singleton()`` first.
    """
    global _pii_store_singleton
    if _pii_store_singleton is not None:
        # NP01: raise ValueError instead of assert (assert is stripped
        # by python -O).
        if table_name is not None:
            if _pii_store_singleton._table_name != table_name:
                raise ValueError(
                    f"DynamoPiiStore singleton table mismatch: "
                    f"existing={_pii_store_singleton._table_name}, "
                    f"requested={table_name}"
                )
        return _pii_store_singleton
    if table_name is None:
        from ..config import PII_TABLE
        table_name = PII_TABLE
    _pii_store_singleton = DynamoPiiStore(table_name)
    return _pii_store_singleton


def _reset_pii_store_singleton() -> None:
    """Reset the singleton — for test teardown only."""
    global _pii_store_singleton
    _pii_store_singleton = None
