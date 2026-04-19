"""
Regression wall for the sentence-transformers cache routing contract (T081)
AND for the runtime cache-setup correctness contract (T081 depth, 2026-04-18).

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

The later tests in this file pin the runtime correctness contract on
``_setup_hf_cache_runtime()``. The helper must either set up a readable
cache OR raise ``RuntimeError`` — no silent-swallow path where the helper
exits "successfully" but downstream ST hits a broken cache.

DO NOT WEAKEN
-------------
The ``cache_folder`` kwarg is load-bearing. A future refactor that
removes it as "redundant with the env vars" will reintroduce the exact
T081 failure. This test exists to break the build the moment that
happens. See the expanded docstring on
``contract_agent.data.get_embedding_function`` for the full routing
explanation.

The fail-loud contract in ``_setup_hf_cache_runtime()`` is equally
load-bearing. A future refactor that restores the silent-swallow
``try/except OSError: pass`` pattern will reintroduce the T081 silent-
failure class. The tests on the runtime helper exist to break the build
the moment that happens.
"""

from __future__ import annotations

from pathlib import Path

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


# ---------------------------------------------------------------------------
# Hermetic tests for _setup_hf_cache_runtime() — T081-depth fail-loud contract
#
# These tests NEVER touch the real /var/task or /tmp filesystem. They use a
# small scripted state model keyed by path string, and monkeypatch the
# relevant pathlib.Path and shutil methods to dispatch against it. Other
# Path instances in pathlib internals (e.g. for stdlib imports) keep their
# real behavior because the monkeypatched methods fall through to the
# originals for non-scripted paths.
# ---------------------------------------------------------------------------


# Paths the helper operates on. We dispatch scripted behavior only for
# these; everything else hits the real filesystem (unchanged).
_BAKED = "/var/task/hf_cache"
_RUNTIME = "/tmp/hf_cache"
_HUB_SRC = "/var/task/hf_cache/hub"
_HUB_LINK = "/tmp/hf_cache/hub"
_EXPECTED = (
    "/tmp/hf_cache/hub/"
    "models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2/"
    "refs/main"
)


class _PathState:
    """In-memory scripted state for a handful of pathlib.Path queries.

    Keys are str(Path). Values describe is_dir / is_file / is_symlink /
    exists per-path. Only paths explicitly registered are scripted;
    everything else falls through to real pathlib behavior. This keeps
    the test hermetic for the helper's queries without breaking unrelated
    Path usage elsewhere in the process (including inside shutil and
    pathlib internals).
    """

    def __init__(self):
        self._state: dict[str, dict[str, bool]] = {}

    def set(self, path: str, *, is_dir=False, is_file=False, is_symlink=False, exists=None):
        if exists is None:
            exists = is_dir or is_file or is_symlink
        self._state[path] = {
            "is_dir": is_dir,
            "is_file": is_file,
            "is_symlink": is_symlink,
            "exists": exists,
        }

    def has(self, path: str) -> bool:
        return path in self._state

    def query(self, path: str, attr: str) -> bool:
        return self._state[path][attr]


@pytest.fixture
def path_state(monkeypatch):
    """Install scripted is_dir/is_file/is_symlink/exists on pathlib.Path.

    The monkeypatches dispatch based on str(self): if the path is in the
    scripted state, return the scripted answer; otherwise fall through to
    the real pathlib implementation. This keeps unrelated Path usage in
    the process (stdlib imports, etc.) unchanged.
    """
    state = _PathState()

    real_is_dir = Path.is_dir
    real_is_file = Path.is_file
    real_is_symlink = Path.is_symlink
    real_exists = Path.exists

    def fake_is_dir(self):
        p = str(self)
        if state.has(p):
            return state.query(p, "is_dir")
        return real_is_dir(self)

    def fake_is_file(self):
        p = str(self)
        if state.has(p):
            return state.query(p, "is_file")
        return real_is_file(self)

    def fake_is_symlink(self):
        p = str(self)
        if state.has(p):
            return state.query(p, "is_symlink")
        return real_is_symlink(self)

    def fake_exists(self):
        p = str(self)
        if state.has(p):
            return state.query(p, "exists")
        return real_exists(self)

    monkeypatch.setattr(Path, "is_dir", fake_is_dir)
    monkeypatch.setattr(Path, "is_file", fake_is_file)
    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    monkeypatch.setattr(Path, "exists", fake_exists)

    return state


def _neutralize_mutations(monkeypatch):
    """Make mkdir/unlink/rmtree no-ops so the helper's cleanup logic does
    not attempt to touch a real filesystem. Called by every runtime test
    that passes the ``baked.is_dir()`` gate.
    """
    monkeypatch.setattr(Path, "mkdir", lambda self, **kwargs: None)
    monkeypatch.setattr(Path, "unlink", lambda self, **kwargs: None)
    import shutil as _shutil
    monkeypatch.setattr(_shutil, "rmtree", lambda path, **kwargs: None)


def test_setup_hf_cache_runtime_raises_when_verification_fails(path_state, monkeypatch):
    """End-state verification catches the case where mechanical setup
    succeeded (mkdir + symlink_to both returned) but the expected baked
    model file is not readable through the runtime path. In that case we
    MUST raise ``RuntimeError`` rather than returning success — silently
    returning would let downstream ST fall back to mean-pooling.
    """
    # State: inside Lambda container (baked dir exists). No prior warm-
    # container state. Symlink target (hub_src) exists. Expected file
    # (refs/main) does NOT exist through the runtime path — the post-
    # setup verification must catch this.
    path_state.set(_BAKED, is_dir=True)
    path_state.set(_RUNTIME, is_dir=False, exists=False)
    path_state.set(_HUB_SRC, is_dir=True)
    path_state.set(_HUB_LINK, is_symlink=False, is_file=False, exists=False)
    path_state.set(_EXPECTED, is_file=False, exists=False)

    _neutralize_mutations(monkeypatch)

    # symlink_to succeeds (mechanical success). Verification then fails
    # because _EXPECTED is_file=False.
    monkeypatch.setattr(Path, "symlink_to", lambda self, target, **kwargs: None)

    from contract_agent.data import _setup_hf_cache_runtime

    with pytest.raises(RuntimeError, match="verification failed"):
        _setup_hf_cache_runtime()


def test_setup_hf_cache_runtime_falls_back_to_copytree_on_symlink_failure(
    path_state, monkeypatch, capsys
):
    """When ``symlink_to`` raises ``OSError`` (permissions, filesystem
    edge), the helper MUST:

    1. Print ``HF_SYMLINK_FAIL:`` (observability preserved from 01505fd).
    2. Call ``shutil.copytree`` as the fallback strategy.
    3. Run end-state verification on the copytree result.

    The pre-hardening code silently swallowed the OSError (log-and-pray);
    this test pins the real fallback behavior.
    """
    path_state.set(_BAKED, is_dir=True)
    path_state.set(_RUNTIME, is_dir=False, exists=False)
    path_state.set(_HUB_SRC, is_dir=True)
    path_state.set(_HUB_LINK, is_symlink=False, is_file=False, exists=False)
    # Verification passes AFTER copytree runs — we toggle this via the
    # copytree stub below so the assertions can check ordering.
    path_state.set(_EXPECTED, is_file=True)

    _neutralize_mutations(monkeypatch)

    def failing_symlink(self, target, **kwargs):
        raise OSError("simulated permission denied")

    monkeypatch.setattr(Path, "symlink_to", failing_symlink)

    copytree_calls: list[tuple[str, str]] = []

    def fake_copytree(src, dst, **kwargs):
        copytree_calls.append((str(src), str(dst)))
        # dirs_exist_ok must be passed by the helper — without it, copytree
        # would raise if the dest exists. Assert the kwarg is forwarded.
        assert kwargs.get("dirs_exist_ok") is True, (
            "helper must pass dirs_exist_ok=True to shutil.copytree so "
            "cleanup churn on warm containers does not break fallback"
        )
        return dst

    import shutil as _shutil
    monkeypatch.setattr(_shutil, "copytree", fake_copytree)

    from contract_agent.data import _setup_hf_cache_runtime

    # Must not raise — copytree fallback succeeds, verification passes.
    _setup_hf_cache_runtime()

    out = capsys.readouterr().out
    assert "HF_SYMLINK_FAIL:" in out, (
        "observability print from 01505fd must survive into the fallback "
        "path — future CloudWatch investigations depend on this log line"
    )
    assert "OSError" in out
    assert "simulated permission denied" in out

    assert len(copytree_calls) == 1, (
        f"copytree must be called exactly once as the fallback; got "
        f"{len(copytree_calls)} calls"
    )
    assert copytree_calls[0] == (_HUB_SRC, _HUB_LINK), (
        f"copytree src/dst drifted; got {copytree_calls[0]!r}"
    )


def test_setup_hf_cache_runtime_skips_when_already_set_up(path_state, monkeypatch):
    """Warm-container guard: if ``hub_link`` is already a symlink AND the
    expected file is readable through it, the helper MUST return without
    touching symlink_to or copytree. The pre-hardening guard
    (``runtime.exists() and not runtime.is_symlink()``) checked the wrong
    thing — a regular-dir runtime passed the check and short-circuited
    even on first-invocation-with-broken-state, because the guard was a
    proxy instead of the real target state.
    """
    path_state.set(_BAKED, is_dir=True)
    # Warm state: runtime dir exists, hub link is a symlink, expected file
    # is readable. Helper should early-return without mutation.
    path_state.set(_RUNTIME, is_dir=True, exists=True)
    path_state.set(_HUB_SRC, is_dir=True)
    path_state.set(_HUB_LINK, is_symlink=True, exists=True)
    path_state.set(_EXPECTED, is_file=True)

    symlink_calls: list[tuple[str, str]] = []
    copytree_calls: list[tuple[str, str]] = []

    def fake_symlink_to(self, target, **kwargs):
        symlink_calls.append((str(self), str(target)))

    def fake_copytree(src, dst, **kwargs):
        copytree_calls.append((str(src), str(dst)))

    monkeypatch.setattr(Path, "symlink_to", fake_symlink_to)
    monkeypatch.setattr(Path, "mkdir", lambda self, **kwargs: None)
    monkeypatch.setattr(Path, "unlink", lambda self, **kwargs: None)
    import shutil as _shutil
    monkeypatch.setattr(_shutil, "copytree", fake_copytree)
    monkeypatch.setattr(_shutil, "rmtree", lambda path, **kwargs: None)

    from contract_agent.data import _setup_hf_cache_runtime

    _setup_hf_cache_runtime()

    assert symlink_calls == [], (
        "warm-container guard failed: symlink_to was called when the "
        "cache was already set up. The guard now checks real target "
        "state (is_symlink + is_file); a regression that restores the "
        "proxy check (runtime.exists() and not runtime.is_symlink()) "
        "would make this firing path non-idempotent"
    )
    assert copytree_calls == [], (
        "warm-container guard failed: copytree was called on a "
        "container where the cache was already set up — this would "
        "cost 1-3 s on every warm invocation in a pathological fallback "
        "loop"
    )


def test_setup_hf_cache_runtime_raises_when_both_strategies_fail(
    path_state, monkeypatch, capsys
):
    """Defense in depth: if BOTH ``symlink_to`` and ``shutil.copytree``
    raise ``OSError``, the helper MUST raise ``RuntimeError`` with both
    underlying errors chained. Module import then fails, Lambda Init
    fails cleanly, and the alarm fires. This replaces the pre-hardening
    behavior where the helper silently returned "successfully" after a
    symlink failure and downstream ST hit a missing cache.
    """
    path_state.set(_BAKED, is_dir=True)
    path_state.set(_RUNTIME, is_dir=False, exists=False)
    path_state.set(_HUB_SRC, is_dir=True)
    path_state.set(_HUB_LINK, is_symlink=False, is_file=False, exists=False)
    # Verification would also fail, but copytree raises first and must
    # short-circuit into RuntimeError before verification runs.
    path_state.set(_EXPECTED, is_file=False, exists=False)

    _neutralize_mutations(monkeypatch)

    def failing_symlink(self, target, **kwargs):
        raise OSError("simulated symlink EACCES")

    def failing_copytree(src, dst, **kwargs):
        raise OSError("simulated copytree ENOSPC")

    monkeypatch.setattr(Path, "symlink_to", failing_symlink)
    import shutil as _shutil
    monkeypatch.setattr(_shutil, "copytree", failing_copytree)

    from contract_agent.data import _setup_hf_cache_runtime

    with pytest.raises(RuntimeError) as exc_info:
        _setup_hf_cache_runtime()

    msg = str(exc_info.value)
    assert "symlink" in msg and "copytree" in msg, (
        f"RuntimeError must mention both failure modes; got: {msg!r}"
    )
    assert "EACCES" in msg or "ENOSPC" in msg, (
        f"RuntimeError must surface the underlying OSError detail for "
        f"CloudWatch triage; got: {msg!r}"
    )

    out = capsys.readouterr().out
    assert "HF_SYMLINK_FAIL:" in out, (
        "observability print must fire even when both strategies fail — "
        "it's the first signal in CloudWatch that setup went sideways"
    )


def test_setup_hf_cache_runtime_proceeds_when_symlink_exists_but_target_missing(
    path_state, monkeypatch
):
    """F02 regression wall: pins the ONLY state where the NEW guard
    (``hub_link.is_symlink() and expected.is_file()``) and the OLD guard
    (``runtime.exists() and not runtime.is_symlink()``) behave differently.

    Scripted broken-warm state:
        * ``_RUNTIME`` is a regular dir (``exists=True, is_symlink=False``).
          The OLD guard would short-circuit here (``True and True``),
          returning silently and leaving the broken cache in place —
          downstream ST would then fall back to mean-pooling.
        * ``_HUB_LINK`` is a stale symlink (``is_symlink=True``) from a
          prior failed init.
        * ``_EXPECTED`` is NOT readable (``is_file=False``) — the broken-
          bake condition the fail-loud contract must catch.

    Under the NEW guard, ``is_symlink=True and is_file=False`` → falls
    through; cleanup unlinks the stale symlink, primary symlink_to is
    attempted, end-state verification then fails because ``_EXPECTED``
    stays ``is_file=False`` throughout — ``RuntimeError`` is raised.

    Regression this catches: any mutation restoring the old
    ``runtime.exists() and not runtime.is_symlink()`` guard (F02).
    That would make this test fail because the helper would return
    silently instead of raising.
    """
    path_state.set(_BAKED, is_dir=True)
    path_state.set(_RUNTIME, is_dir=True, is_symlink=False, exists=True)
    path_state.set(_HUB_SRC, is_dir=True)
    path_state.set(_HUB_LINK, is_symlink=True, exists=True, is_file=False)
    path_state.set(_EXPECTED, is_file=False, exists=False)

    _neutralize_mutations(monkeypatch)

    symlink_calls: list[tuple[str, str]] = []
    copytree_calls: list[tuple[str, str]] = []

    def fake_symlink_to(self, target, **kwargs):
        symlink_calls.append((str(self), str(target)))

    def fake_copytree(src, dst, **kwargs):
        copytree_calls.append((str(src), str(dst)))
        return dst

    monkeypatch.setattr(Path, "symlink_to", fake_symlink_to)
    import shutil as _shutil
    monkeypatch.setattr(_shutil, "copytree", fake_copytree)

    from contract_agent.data import _setup_hf_cache_runtime

    with pytest.raises(RuntimeError, match="verification failed"):
        _setup_hf_cache_runtime()

    # The helper MUST have fallen through the guard and attempted setup.
    # If the OLD guard is restored, this assertion fails because the
    # helper short-circuits before either strategy runs.
    assert len(symlink_calls) + len(copytree_calls) >= 1, (
        "F02 regression: helper took the early-return path on broken-warm "
        "state (is_symlink=True, is_file=False). A mutation restoring the "
        "old ``runtime.exists() and not runtime.is_symlink()`` guard would "
        "cause this — the cache stays broken and downstream ST falls back "
        "to mean-pooling silently"
    )
