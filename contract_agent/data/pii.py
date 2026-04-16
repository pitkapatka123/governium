# ============================================================
# PII Detection & Pseudonymization Pipeline
# Ref: Whitepaper Phase 2 task #19,42 (compliance items)
#
# Uses spaCy NER to detect personal names, УНИК numbers,
# signatures, phone numbers in BG/EN text. Replaces with UUIDs.
# Stores UUID→original mapping in a separate store (local JSON
# or DynamoDB) for GDPR Art.17 erasure.
#
# spaCy models on EFS (DEC-063 pending):
#   Per-language spaCy models live on EFS at
#   /mnt/efs/models/spacy/{model_name}/. An in-memory LRU cache
#   (capacity=5) bounds RAM while keeping hot languages warm
#   across Lambda invocations in the same container. Fallback
#   chain: {lang}_core_{suffix}_sm → xx_ent_wiki_sm → PiiScrubFailed.
#
# Fail-closed semantics (DEC-020 / pre-v0.1 S04):
#   _load_spacy_model raises PiiScrubFailed when BOTH the primary
#   per-language model AND the xx_ent_wiki_sm multilingual fallback
#   fail to load. Callers choose fail-open (ingest._process_pii
#   via _get_model's graceful wrapper) or fail-closed (external
#   search via router._scrub_pii's sentinel abort).
# ============================================================

import re
import json
import uuid
import os
import gc
import time
import logging
import threading
from collections import OrderedDict
from datetime import datetime, timezone

from ..logging_utils import hash_filename

logger = logging.getLogger(__name__)


# ============================================================
# PII scrub failure exception (fail-closed marker)
# ============================================================


class PiiScrubFailed(Exception):
    """Raised when spaCy model loading exhausts the EFS fallback chain.

    DEC-020 fail-closed: the external-search path (router._scrub_pii)
    treats this as a scrub failure and aborts the search rather than
    leaking unscrubbed PII to external providers. The ingestion path
    (ingest._process_pii) catches it and fails open (chunks stored
    without pseudonymization, CloudWatch alarm on the log line).
    """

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


# ============================================================
# spaCy-on-EFS per-language model loader (DEC-063 pending)
#
# Models live at /mnt/efs/models/spacy/{model_name}/. The LRU
# cache is bounded at 5 models (typical resident set well under
# 200 MB). Loading is thread-safe via double-checked locking so
# cache hits don't pay for lock acquisition on the hot path.
# ============================================================

# Root of the spaCy model tree on the Lambda-mounted EFS volume.
# Overridable via env var for local development and tests.
#
# Env-var name (Cycle 1 F03): infrastructure/governium-infra/modules/lambda
# sets SPACY_MODELS_PATH (plural, matches CHROMADB_PATH in config.py).
# Backend reads the exact same name so the infra contract is one-to-one.
_EFS_MODEL_ROOT = os.environ.get("SPACY_MODELS_PATH", "/mnt/efs/models/spacy")

# Per-language suffix map. English and Chinese use "_core_web_sm";
# Japanese, Korean, and the 17 European languages use "_core_news_sm".
# Bulgarian has no spaCy model — it routes through the fallback
# chain directly and is additionally handled by the Sonnet primary
# path in router._extract_names_via_llm (DEC-059 + BG dual-path).
_LANG_SUFFIX_MAP: dict[str, str] = {
    # Latin / CJK with web-trained corpora
    "en": "web",
    "zh": "web",
    # European news corpora
    "fr": "news", "es": "news", "it": "news", "pt": "news",
    "nl": "news", "el": "news", "pl": "news", "ro": "news",
    "da": "news", "sv": "news", "fi": "news", "lt": "news",
    "nb": "news", "hr": "news", "sl": "news", "uk": "news",
    "ru": "news",
    # Asian news corpora
    "ja": "news", "ko": "news",
}

# Multilingual fallback (~170 languages, ~15 MB) — also the
# primary entry point for Bulgarian and any language not in the
# suffix map.
_XX_MODEL_NAME = "xx_ent_wiki_sm"

# Bounded LRU cache of loaded spacy.Language instances.
_LRU_CAPACITY = 5
_MODEL_CACHE: "OrderedDict[str, object]" = OrderedDict()
_CACHE_LOCK = threading.Lock()

# Per-language loading locks (Cycle 1 T01). The fast-path cache read
# uses _CACHE_LOCK only briefly. For cache misses, we take a
# per-language lock so that N concurrent callers for the SAME lang
# serialize into exactly ONE spacy.load() call — the first wins, the
# rest observe the published cache entry on re-check. Different langs
# load in parallel because they have distinct locks. This preserves
# the "no blocking across languages" property while honoring the
# docstring contract "exactly one load in the common case" even under
# a `threading.Barrier(N)` stress test.
_LOADING_LOCKS: dict[str, threading.Lock] = {}
_LOADING_LOCKS_GUARD = threading.Lock()


def _get_loading_lock(lang: str) -> threading.Lock:
    """Return the per-language loading lock, creating it lazily under
    a short-lived guard lock."""
    lock = _LOADING_LOCKS.get(lang)
    if lock is not None:
        return lock
    with _LOADING_LOCKS_GUARD:
        lock = _LOADING_LOCKS.get(lang)
        if lock is None:
            lock = threading.Lock()
            _LOADING_LOCKS[lang] = lock
    return lock


def _build_model_name(lang: str) -> str | None:
    """Compose the spaCy model name for a language code.

    Returns None for languages that have no dedicated spaCy model
    (Bulgarian, plus any unknown code). The caller routes those
    languages directly to the xx_ent_wiki_sm fallback.
    """
    suffix = _LANG_SUFFIX_MAP.get(lang)
    if suffix is None:
        return None
    return f"{lang}_core_{suffix}_sm"


def _load_from_efs(model_name: str):
    """Low-level spacy.load from the EFS model root. Raises OSError
    on missing model. Import spacy lazily to keep cold starts cheap
    when no PII scrub runs on a given invocation.

    Defense-in-depth (Cycle 1 F01): pip-installed spaCy model wheels
    typically unpack as ``<root>/<model_name>/<model_name-version>/meta.json``
    (nested versioned subdir). The infra-engineer's ``upload.sh`` is
    expected to flatten the layout so ``<root>/<model_name>/meta.json``
    resolves directly. If layout drift ever reappears (e.g. a pip
    version bump changes the install tree), we fall back to a
    single level of globbing ``<root>/<model_name>/*/meta.json`` and
    load from that subdir. Both layouts raise the SAME OSError if
    neither yields a valid model, so the fail-closed contract in
    ``_load_spacy_model`` (raise PiiScrubFailed) is preserved.
    """
    import spacy
    import glob

    flat_path = os.path.join(_EFS_MODEL_ROOT, model_name)
    # Observability (Cycle 1 P2-a): measure the spacy.load() wall
    # clock so operators can page on EFS-throughput regressions via a
    # CloudWatch metric filter on the "spacy_model_load" event line.
    # We log ONLY the model name, duration, and which layout variant
    # served the load (flat vs nested glob fallback). No user text,
    # no tenant id, no PII.
    try:
        t0 = time.monotonic()
        result = spacy.load(flat_path)
        duration_ms = int((time.monotonic() - t0) * 1000)
        logger.info(
            "spacy_model_load model_name=%s duration_ms=%d path_variant=flat",
            model_name, duration_ms,
        )
        return result
    except OSError as flat_err:
        # spaCy raises OSError with codes like "[E053] Could not read
        # meta.json". Glob one level deep for a versioned subdir that
        # does contain meta.json (tolerates pip's default unpack tree).
        nested_candidates = sorted(
            glob.glob(os.path.join(flat_path, "*", "meta.json"))
        )
        if not nested_candidates:
            # No nested meta.json either — re-raise the original
            # flat-path error so callers see the first, most
            # informative failure.
            raise
        nested_dir = os.path.dirname(nested_candidates[0])
        logger.info(
            "spaCy model '%s' not found at flat path (%s); "
            "using nested versioned subdir %s",
            model_name, type(flat_err).__name__, nested_dir,
        )
        t0 = time.monotonic()
        result = spacy.load(nested_dir)
        duration_ms = int((time.monotonic() - t0) * 1000)
        logger.info(
            "spacy_model_load model_name=%s duration_ms=%d path_variant=nested",
            model_name, duration_ms,
        )
        return result


def _load_spacy_model(lang: str = "en"):
    """Load the spaCy model for a language from EFS with LRU cache.

    Fallback chain:
        1. Primary: {lang}_core_{suffix}_sm (from _LANG_SUFFIX_MAP)
        2. Fallback: xx_ent_wiki_sm
        3. Failure: raise PiiScrubFailed (fail-closed per DEC-020)

    The cache is a bounded OrderedDict; the 6th distinct model
    evicts the oldest. Access order is refreshed on hit.

    Locking strategy (Cycle 1 T01 — strengthened from prior version):
      - ``_CACHE_LOCK`` guards ``_MODEL_CACHE`` mutations. Cache hits
        take it only to bump recency. Cheap.
      - ``_get_loading_lock(lang)`` is a per-language mutex around
        the actual spacy.load() call. Under a ``threading.Barrier(N)``
        stress test, N concurrent misses for the same lang all
        contend on this per-language lock; the FIRST thread performs
        the load and publishes, the rest re-check the cache inside
        the lock and return the published entry WITHOUT calling
        spacy.load. Different languages still load in parallel
        because they hold distinct per-lang locks.

    Observability: logs which model was actually used (primary vs
    fallback) but NEVER logs the scrubbed text.
    """
    cache_key = lang

    # Fast path — check-and-refresh under the lock. Holding the
    # lock for the LRU refresh is unavoidable (OrderedDict.move_to_end
    # is not atomic) but cheap.
    with _CACHE_LOCK:
        cached = _MODEL_CACHE.get(cache_key)
        if cached is not None:
            _MODEL_CACHE.move_to_end(cache_key)
            return cached

    # Slow path — serialize per-language loads so that N racing
    # misses for the same lang produce exactly one spacy.load() call.
    loading_lock = _get_loading_lock(cache_key)
    with loading_lock:
        # Re-check inside the per-lang lock: if another thread just
        # finished loading and published, use its result.
        with _CACHE_LOCK:
            cached = _MODEL_CACHE.get(cache_key)
            if cached is not None:
                _MODEL_CACHE.move_to_end(cache_key)
                return cached

        primary_name = _build_model_name(lang)
        loaded = None
        chosen_name = None
        try:
            if primary_name is not None:
                try:
                    loaded = _load_from_efs(primary_name)
                    chosen_name = primary_name
                except (OSError, IOError) as primary_err:
                    logger.info(
                        "spaCy primary model '%s' unavailable on EFS (%s); "
                        "falling back to '%s'",
                        primary_name, type(primary_err).__name__,
                        _XX_MODEL_NAME,
                    )
                    loaded = _load_from_efs(_XX_MODEL_NAME)
                    chosen_name = _XX_MODEL_NAME
            else:
                # No dedicated model for this language (e.g. Bulgarian,
                # unknown codes) — go straight to the multilingual model.
                loaded = _load_from_efs(_XX_MODEL_NAME)
                chosen_name = _XX_MODEL_NAME
        except (OSError, IOError) as fallback_err:
            # Second failure — both primary and xx_ent_wiki_sm are
            # unreachable. Fail-closed so external-search paths abort
            # rather than leak unscrubbed PII.
            logger.error(
                "spaCy fallback '%s' also unavailable on EFS (%s) — "
                "fail-closed for lang=%s",
                _XX_MODEL_NAME, type(fallback_err).__name__, lang,
            )
            raise PiiScrubFailed(
                f"spaCy model load exhausted fallback chain for lang={lang}: "
                f"{fallback_err}"
            ) from fallback_err

        logger.debug("spaCy model '%s' loaded for lang=%s", chosen_name, lang)

        # Publish to cache under the cache lock. No re-check race is
        # possible here (per-lang lock guarantees single writer).
        with _CACHE_LOCK:
            _MODEL_CACHE[cache_key] = loaded
            _MODEL_CACHE.move_to_end(cache_key)
            evicted_any = False
            while len(_MODEL_CACHE) > _LRU_CAPACITY:
                _MODEL_CACHE.popitem(last=False)
                evicted_any = True
        # RSS-drift defense (Cycle 1 P1-b). spaCy ``Language`` objects
        # hold C-extension buffers (thinc, Cython) that generational GC
        # only reclaims on a minor-GC pass. Under sustained multilingual
        # traffic the evicted Language would linger across several
        # invocations, pushing resident set past the 5-model bound
        # we rely on to size Lambda memory. An explicit ``gc.collect()``
        # immediately after eviction forces reclamation and keeps the
        # cache's steady-state RSS tight. No correctness impact — pure
        # memory hygiene. Runs OUTSIDE the cache lock so hot-path
        # readers don't block on full-GC pause.
        if evicted_any:
            gc.collect()
        return loaded


def _reset_spacy_cache() -> None:
    """Test helper — clear the LRU cache and per-language locks
    between tests. Without the lock dict reset, a test that stressed
    thread-safety under a Barrier would inherit a stale lock from a
    prior test run and mask real contention."""
    with _CACHE_LOCK:
        _MODEL_CACHE.clear()
    with _LOADING_LOCKS_GUARD:
        _LOADING_LOCKS.clear()


# Legacy per-test compatibility: some existing tests monkeypatch
# `_get_model` directly to return None (disables spaCy for regex
# isolation tests). The new graceful wrapper preserves that
# contract: returns None instead of propagating PiiScrubFailed so
# that `detect_pii` continues to run the regex backstop in
# ingestion contexts where fail-open is policy.
#
# (T04 cleanup: the previously-retained ``_models`` legacy dict was
# removed. Grep confirmed zero production callers; the only import
# was an unused one in ``tests/test_pii.py``. The live LRU is
# ``_MODEL_CACHE`` above.)


def _get_model(lang: str = "en"):
    """Graceful wrapper around _load_spacy_model.

    Returns None on any PiiScrubFailed / ImportError (spaCy not
    installed on dev machines) so that `detect_pii` can continue
    to run the regex backstop. External-search code that needs
    fail-closed guarantees calls `_load_spacy_model` directly.
    """
    try:
        return _load_spacy_model(lang)
    except PiiScrubFailed as e:
        logger.warning(
            "spaCy NER disabled for lang=%s (fail-open): %s", lang, e,
        )
        return None
    except ImportError:
        logger.warning("spaCy not installed. PII detection disabled.")
        return None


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
            logger.warning(
                "Failed to load PII mappings for file_hash=%s: %s",
                hash_filename(source_file), e,
            )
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
            logger.warning(
                "Failed to delete PII mappings for file_hash=%s: %s",
                hash_filename(source_file), e,
            )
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
