"""
Regression wall for the sentence-transformers cache routing contract (T081).

WHY THIS TEST EXISTS
--------------------
Diagnostic cycle A/B (2026-04-18) reproduced a silent production failure:

1.  The Dockerfile bakes the multilingual-MiniLM-L12 weights into
    ``/var/task/hf_cache/hub`` and the runtime ``_setup_hf_cache_runtime()``
    symlink exposes them at ``/tmp/hf_cache/hub`` (Lambda writable FS).
2.  Infra sets ``HF_HOME=/tmp/hf_cache``, ``HF_HUB_OFFLINE=1``,
    ``TRANSFORMERS_OFFLINE=1``, ``SENTENCE_TRANSFORMERS_HOME=/tmp/hf_cache``.
3.  ``get_embedding_function()`` called
    ``SentenceTransformerEmbeddingFunction(model_name=...)`` with NO
    ``cache_folder`` kwarg.
4.  sentence_transformers ignored the env vars for its top-level cache and
    defaulted to ``~/.cache/torch/sentence_transformers/`` — the baked
    weights at ``/tmp/hf_cache/hub`` were never looked at.
5.  ST fell through to ``huggingface_hub`` to download the weights fresh.
6.  ``huggingface_hub`` honored ``HF_HUB_OFFLINE=1`` and refused.
7.  ST caught the error and silently fell back to a mean-pooling initialization —
    producing numerically valid BUT semantically-broken embeddings.

The fix was a one-line change: pass ``cache_folder="/tmp/hf_cache/hub"``
to ``SentenceTransformerEmbeddingFunction``.

Failure class H3 (from the diagnostic report): a local test suite that
does not set ``HF_HUB_OFFLINE=1`` will silently allow ST to download
from huggingface.co, produce a "real" embedding, and pass — while the
exact same code in the Lambda container (where HF_HUB_OFFLINE=1) falls
back to mean-pooling. The test below is therefore HERMETIC: it never
invokes SentenceTransformerEmbeddingFunction's real constructor and never
touches the network. It monkeypatches the constructor to capture the
kwargs and asserts the cache_folder contract is intact.

DO NOT WEAKEN
-------------
The ``cache_folder`` kwarg is load-bearing. A future refactor that
removes it as "redundant with the env vars" will reintroduce the exact
T081 failure. This test exists to break the build the moment that
happens. See the expanded docstring on
``contract_agent.data.get_embedding_function`` for the full routing
explanation.
"""

from __future__ import annotations

import pytest


def test_get_embedding_function_passes_cache_folder_kwarg(monkeypatch):
    """
    ``get_embedding_function()`` MUST construct
    ``SentenceTransformerEmbeddingFunction`` with both:

        model_name    == "paraphrase-multilingual-MiniLM-L12-v2"
        cache_folder  == "/tmp/hf_cache/hub"

    The ``cache_folder`` kwarg routes sentence_transformers to the baked
    model cache exposed at ``/tmp/hf_cache/hub`` (see
    ``_setup_hf_cache_runtime`` in ``contract_agent.data``). Without it,
    sentence_transformers uses its own default (``~/.cache/torch/...``),
    ignores the baked cache, and falls through to a network fetch that
    ``HF_HUB_OFFLINE=1`` then blocks — silently producing mean-pooled
    nonsense embeddings.

    This is the diagnostic root cause of T081. Pinning the contract at
    the kwarg layer catches any future refactor that drops it before the
    bad embeddings ever reach production.
    """
    # Capture the call into the chromadb helper without invoking the real
    # sentence_transformers constructor (which would try to load the model
    # from disk or network — neither is hermetic).
    captured: dict[str, object] = {}

    class _FakeEmbeddingFunction:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        # Embedding functions are callable; provide a no-op so accidental
        # invocation by other code doesn't explode. This test never calls it.
        def __call__(self, texts):  # pragma: no cover - defensive stub
            return [[0.0] * 384 for _ in texts]

    # The import inside get_embedding_function is deferred
    # (``from chromadb.utils.embedding_functions import ...`` is local to
    # the function body), so monkeypatching the attribute on the module
    # intercepts the real lookup at call time.
    import chromadb.utils.embedding_functions as ef_mod

    monkeypatch.setattr(
        ef_mod,
        "SentenceTransformerEmbeddingFunction",
        _FakeEmbeddingFunction,
    )

    from contract_agent.data import get_embedding_function

    result = get_embedding_function()

    # Sanity: the stub was actually used (no accidental fallthrough to the
    # real class because the import path diverged).
    assert isinstance(result, _FakeEmbeddingFunction), (
        "get_embedding_function() did not construct the monkeypatched "
        "SentenceTransformerEmbeddingFunction — the import path has "
        "drifted away from chromadb.utils.embedding_functions. Update "
        "this test to follow the new path and re-verify the kwarg "
        "contract."
    )

    # The model_name contract (DEC-044 / S-03 model pin).
    assert captured.get("model_name") == "paraphrase-multilingual-MiniLM-L12-v2", (
        f"model_name drifted from the pinned multilingual model; got "
        f"{captured.get('model_name')!r}. Changing the model requires a "
        f"DEC entry and full re-ingestion of every tenant collection — "
        f"existing ChromaDB vectors would be incompatible."
    )

    # The T081 contract: cache_folder MUST route ST to the baked cache.
    assert captured.get("cache_folder") == "/tmp/hf_cache/hub", (
        f"cache_folder drifted from '/tmp/hf_cache/hub'; got "
        f"{captured.get('cache_folder')!r}. This kwarg is load-bearing — "
        f"without it, sentence_transformers ignores the baked model "
        f"cache and falls through to a HuggingFace network fetch that "
        f"HF_HUB_OFFLINE=1 blocks, silently producing mean-pooled "
        f"nonsense embeddings. See T081 diagnostic (2026-04-18) and the "
        f"docstring on contract_agent.data.get_embedding_function."
    )


def test_get_embedding_function_does_not_drop_cache_folder_when_other_kwargs_added(
    monkeypatch,
):
    """
    Guard against a refactor that adds a new kwarg (e.g. ``device=``,
    ``trust_remote_code=``) but accidentally drops ``cache_folder`` in
    the edit. The previous test asserts ``cache_folder`` is present; this
    one additionally asserts it is present REGARDLESS of what else the
    caller is passing — so a diff that replaces the kwarg dict wholesale
    still trips the wall.

    Implementation detail: we call the helper once, then inspect every
    captured kwarg. The contract here is narrow: (a) at least the two
    required kwargs are present, (b) no other kwarg accidentally
    ``cache_folder``-shadows (e.g. a mistaken ``cache_dir=`` that looks
    correct but is the wrong parameter name for ST's constructor).
    """
    captured: dict[str, object] = {}

    class _FakeEmbeddingFunction:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    import chromadb.utils.embedding_functions as ef_mod

    monkeypatch.setattr(
        ef_mod,
        "SentenceTransformerEmbeddingFunction",
        _FakeEmbeddingFunction,
    )

    from contract_agent.data import get_embedding_function

    get_embedding_function()

    # cache_folder is the ONLY correct parameter name for ST's cache
    # routing. Guard against a future edit that uses a plausible-looking
    # but wrong name (cache_dir, cache_path, model_cache, ...) and
    # silently breaks the routing while looking correct in review.
    plausible_but_wrong = {"cache_dir", "cache_path", "model_cache", "hf_cache"}
    wrong_names_present = plausible_but_wrong.intersection(captured.keys())
    assert not wrong_names_present, (
        f"get_embedding_function() is passing kwarg(s) {wrong_names_present} "
        f"to SentenceTransformerEmbeddingFunction, but sentence_transformers "
        f"does not recognize those names for cache routing. The correct "
        f"parameter is ``cache_folder``. This kwarg is silently ignored, "
        f"so the baked cache is bypassed and HF_HUB_OFFLINE=1 then breaks "
        f"ingestion. See T081."
    )

    # Absolute keys that must be present regardless of what else the
    # helper is doing.
    required = {"model_name", "cache_folder"}
    missing = required - captured.keys()
    assert not missing, (
        f"get_embedding_function() dropped required kwarg(s) {missing}. "
        f"Both model_name (pinned model contract) and cache_folder (T081 "
        f"cache routing) are load-bearing — see the docstring on "
        f"contract_agent.data.get_embedding_function."
    )
