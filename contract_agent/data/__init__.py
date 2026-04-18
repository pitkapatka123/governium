import os
from pathlib import Path


def _setup_hf_cache_runtime():
    """Runtime HF cache setup for Lambda read-only FS.

    Dockerfile bakes the sentence-transformers model at /var/task/hf_cache/
    (read-only at Lambda runtime per AWS container FS semantics). The HF
    library needs a writable location for metadata (token file, etc.). We
    create /tmp/hf_cache/ (writable) and symlink the hub/ subdir to the
    baked read-only location. Reads resolve through the symlink; writes go
    to /tmp/hf_cache/.

    Idempotent: safe to call on warm-container invocations (symlink check
    prevents re-creation).
    """
    baked = Path("/var/task/hf_cache")
    runtime = Path("/tmp/hf_cache")

    # Only active inside the Lambda container. Local dev uses whatever
    # HF defaults.
    if not baked.is_dir():
        return

    if runtime.exists() and not runtime.is_symlink():
        # Already set up (warm container). Nothing to do.
        return

    runtime.mkdir(parents=True, exist_ok=True)
    hub_link = runtime / "hub"
    hub_src = baked / "hub"
    if hub_src.is_dir() and not hub_link.exists():
        try:
            hub_link.symlink_to(hub_src)
        except OSError as e:
            # Symlink failed; noop (HF will fall back to fresh location).
            # Print for CloudWatch observability — this is the same silent-failure
            # class as T081 (F02 per S12 4-lens audit). If it fires we want to
            # see it in logs rather than re-diagnose identical symptoms.
            print(f"HF_SYMLINK_FAIL: {type(e).__name__} {e!s}")


_setup_hf_cache_runtime()


def get_embedding_function():
    """
    Multilingual embedding model — handles Bulgarian, English, and cross-language queries.
    Single source of truth: used by both ingestion and search.

    WARNING (S-03): Model weights are pinned by commit hash in the Dockerfile.
    Changing the model or its version requires full re-ingestion of ALL tenant
    collections — existing embeddings will be incompatible with new vectors.

    LOCAL DEV WARNING: In the Lambda container, this loads the pre-downloaded
    model (pinned revision). In local dev, SentenceTransformerEmbeddingFunction
    downloads the LATEST version from HuggingFace — which may differ from
    production. Do NOT ingest documents locally and then deploy those vectors
    to production EFS. Always re-ingest in the target environment.

    LOAD-BEARING kwarg ``cache_folder="/tmp/hf_cache/hub"`` (T081 fix):
        sentence-transformers, when given only a model_name, defaults its
        cache path to ``~/.cache/torch/sentence_transformers/`` — NOT the
        huggingface_hub cache under ``$HF_HOME/hub``. The Dockerfile bakes
        the model weights into ``/var/task/hf_cache/hub`` and the runtime
        symlink ``_setup_hf_cache_runtime()`` exposes them at
        ``/tmp/hf_cache/hub`` (Lambda writable FS). Without ``cache_folder``,
        sentence-transformers ignores the baked location entirely, attempts
        a fresh download from huggingface.co, is blocked by
        ``HF_HUB_OFFLINE=1``, and silently falls through to a mean-pooling
        fallback — corrupting embeddings across ingestion and search.
        The env vars ``HF_HOME`` / ``HF_HUB_OFFLINE`` /
        ``TRANSFORMERS_OFFLINE`` / ``SENTENCE_TRANSFORMERS_HOME`` govern
        huggingface_hub's internal behavior (which sentence-transformers
        calls downstream) — they do NOT route the top-level ST cache. Only
        the ``cache_folder`` kwarg does. Do NOT remove it as "redundant
        with env vars" — this is what ``tests/test_embedding_cache.py``
        pins. See T081 diagnostic, 2026-04-18.
    """
    from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
    return SentenceTransformerEmbeddingFunction(
        model_name="paraphrase-multilingual-MiniLM-L12-v2",
        cache_folder="/tmp/hf_cache/hub",
    )
