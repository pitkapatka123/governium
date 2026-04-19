import functools
import shutil
from pathlib import Path


def _setup_hf_cache_runtime():
    """Runtime HF cache setup for Lambda read-only FS. Fail-loud contract.

    Dockerfile bakes the sentence-transformers model at /var/task/hf_cache/
    (read-only at Lambda runtime per AWS container FS semantics). The HF
    library needs a writable location for metadata (token file, etc.). We
    create /tmp/hf_cache/ (writable) and expose the baked hub/ subdir at
    /tmp/hf_cache/hub so reads resolve through it and writes go to
    /tmp/hf_cache/.

    Correctness contract (hardened T081-depth, 2026-04-18):

    1.  Warm-container guard checks the ACTUAL target state — the hub/
        symlink exists AND the expected baked-model file is readable
        through it. The previous guard (``runtime.exists() and not
        runtime.is_symlink()``) returned early after the first successful
        mkdir because ``runtime`` was a regular dir, not a symlink — F02
        per S12 4-lens audit.
    2.  Primary strategy is ``Path.symlink_to`` (fast, ~microseconds). If
        it raises ``OSError`` (permissions, filesystem edge case), we
        print ``HF_SYMLINK_FAIL`` for CloudWatch observability AND fall
        back to ``shutil.copytree`` — the silent-swallow path that was
        patched in 01505fd is now a real fallback, not a log-and-pray.
    3.  Fallback strategy is ``shutil.copytree(dirs_exist_ok=True)`` —
        ~470 MB tmpfs→tmpfs, measured in 1-3 s on Lambda. Acceptable
        once-per-cold-start cost to remove the single-point-of-failure.
    4.  End-state verification reads the pinned ``refs/main`` file
        through the runtime path. If it is not readable after setup
        claims success, we raise ``RuntimeError`` — module import fails,
        Lambda Init fails cleanly, the Lambda alarm fires. Better than
        the prior state where a corrupt cache produced silently-wrong
        mean-pooled embeddings.
    5.  If BOTH strategies fail, we raise ``RuntimeError`` with both
        underlying errors chained. Module import fails. Lambda Init
        fails. No silent fall-through to broken embeddings.

    Idempotent: safe to call on warm-container invocations. The warm
    guard above short-circuits before any mutation.
    """
    baked = Path("/var/task/hf_cache")
    runtime = Path("/tmp/hf_cache")

    # Only active inside the Lambda container. Local dev uses whatever
    # HF defaults.
    if not baked.is_dir():
        return

    hub_src = baked / "hub"
    hub_link = runtime / "hub"
    # The refs/main file is written by the Dockerfile bake step and is the
    # canonical signal that the pinned revision is resolvable. If ST can
    # read this through /tmp/hf_cache/hub/..., ingestion and search will
    # load the correct weights; if it can't, ST falls back to mean-pooling.
    expected = (
        hub_link
        / "models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2"
        / "refs"
        / "main"
    )

    # Warm-container guard: check actual state, not a proxy.
    if hub_link.is_symlink() and expected.is_file():
        return

    runtime.mkdir(parents=True, exist_ok=True)

    # Clear any stale hub_link (broken symlink or leftover dir from a
    # prior failed invocation). symlink_to will raise FileExistsError
    # otherwise.
    if hub_link.is_symlink() or hub_link.exists():
        try:
            if hub_link.is_symlink() or hub_link.is_file():
                hub_link.unlink()
            else:
                shutil.rmtree(hub_link)
        except OSError:
            # If we can't clean up the stale entry, symlink_to and
            # copytree will both fail cleanly below and we will raise.
            pass

    symlink_err: OSError | None = None
    copytree_err: OSError | None = None

    if hub_src.is_dir():
        try:
            hub_link.symlink_to(hub_src)
        except OSError as e:
            # Preserve the 01505fd observability print so CloudWatch shows
            # this firing even in the success-via-fallback path.
            print(f"HF_SYMLINK_FAIL: {type(e).__name__} {e!s}")
            symlink_err = e
            try:
                shutil.copytree(hub_src, hub_link, dirs_exist_ok=True)
            except OSError as copy_err:
                copytree_err = copy_err

    if copytree_err is not None:
        raise RuntimeError(
            f"HF cache setup failed: symlink={symlink_err!r}, "
            f"copytree={copytree_err!r}"
        ) from copytree_err

    # End-state verification: mechanical success is not enough. The
    # downstream ST call reads through hub_link; if the expected file
    # is not reachable, ingestion and search will silently mean-pool.
    if not expected.is_file():
        raise RuntimeError(
            f"HF cache verification failed: {expected} not readable "
            f"after setup (symlink_err={symlink_err!r})"
        )


_setup_hf_cache_runtime()


@functools.lru_cache(maxsize=1)
def get_embedding_function():
    """
    Multilingual embedding model — handles Bulgarian, English, and cross-language queries.
    Single source of truth: used by both ingestion and search.

    MEMOIZATION (T084 P01 residual, 2026-04-18):
        ``@functools.lru_cache(maxsize=1)`` turns this into a module-level
        singleton across the warm container lifetime. The function takes no
        arguments, so ``maxsize=1`` means the first call constructs the
        ``SentenceTransformerEmbeddingFunction`` (which internally
        constructs a ``SentenceTransformer`` — the ~1.5-3 s cost) and every
        subsequent call within the same warm container returns the cached
        instance.

        Rationale: ``ContractSource.__init__`` and the ingestion entrypoint
        both call this helper unconditionally. chromadb's
        ``SentenceTransformerEmbeddingFunction`` does NOT cache the inner
        ``SentenceTransformer`` object — each construction re-instantiates
        it. Without memoization, every ingestion invocation (and every
        ``ContractSource`` build on a search turn) paid that cost again.

        Tests that want a pristine construction call (e.g. to assert the
        ``cache_folder`` kwarg contract in ``test_embedding_cache.py``) MUST
        call ``get_embedding_function.cache_clear()`` before invoking the
        helper, otherwise they will see whatever the first cached call
        produced for that process.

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
