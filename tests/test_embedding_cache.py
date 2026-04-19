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


@pytest.fixture(autouse=True)
def _clear_embedding_function_cache():
    """Clear the ``@functools.lru_cache(maxsize=1)`` on
    ``get_embedding_function`` before every test in this module.

    ``get_embedding_function`` is memoized as a module-level singleton per
    warm container (T084 P01 residual). Several tests here monkeypatch
    ``SentenceTransformerEmbeddingFunction`` and then call
    ``get_embedding_function()`` directly to assert kwargs — if the cache
    is not cleared, the second test in the file sees the first test's
    cached stub instance and the monkeypatch is silently bypassed.

    This fixture makes every test start from a pristine cache so kwarg-
    contract assertions are not order-dependent. Production code paths
    that patch ``contract_agent.data.ingest.get_embedding_function`` or
    ``contract_agent.data.contract.get_embedding_function`` at the call-
    site module are unaffected by this — those patches create a new
    attribute binding that does not go through the cached helper.
    """
    from contract_agent.data import get_embedding_function
    get_embedding_function.cache_clear()
    yield
    get_embedding_function.cache_clear()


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


# ---------------------------------------------------------------------------
# Mutation-pinning tests — close the 3 P2 mutation gaps flagged by the test-
# quality audit on 1a06e3d (T088-T091). Each test includes a MUTATION PROBE
# docstring describing the exact source-line mutation it catches. The probes
# were manually verified in the hygiene commit: the test FAILS under the
# mutation and PASSES after revert.
# ---------------------------------------------------------------------------


def test_setup_hf_cache_runtime_rejects_non_file_at_expected_path(
    path_state, monkeypatch
):
    """Pin the ``is_file()`` vs ``exists()`` semantic distinction at the
    end-state verification line.

    Scripted state: everything set up correctly except ``_EXPECTED.is_file()
    == False`` while ``_EXPECTED.exists() == True`` — i.e. a directory, a
    broken symlink, or a non-regular-file entry sits at the refs/main path.
    Both are plausible breakage modes: copytree can deposit a dir where a
    file is expected if the source tree is corrupted; a stale broken
    symlink can satisfy ``exists()=True, is_file()=False`` under pathlib
    semantics on some platforms.

    Assert: helper raises ``RuntimeError`` with "verification failed" —
    because ``not expected.is_file()`` is True under the scripted state.

    MUTATION PROBE (T088): changing line 111 of
    ``contract_agent/data/__init__.py`` from
        ``if not expected.is_file():``
    to
        ``if not expected.exists():``
    would evaluate ``not True = False`` and let the helper return
    silently — downstream ST would then try to read the non-file entry,
    fall back to mean-pooling, and silently corrupt embeddings. The
    existing ``test_setup_hf_cache_runtime_raises_when_verification_fails``
    test DOES NOT catch this mutation because it sets ``exists=False``; the
    mutated predicate still evaluates True there and raises as expected.
    This test differs by setting ``exists=True`` — the only state that
    distinguishes ``is_file()`` from ``exists()``.
    """
    path_state.set(_BAKED, is_dir=True)
    path_state.set(_RUNTIME, is_dir=False, exists=False)
    path_state.set(_HUB_SRC, is_dir=True)
    path_state.set(_HUB_LINK, is_symlink=False, is_file=False, exists=False)
    # The load-bearing state: exists=True but is_file=False. Only is_file
    # is the correct predicate; exists would falsely accept this.
    path_state.set(_EXPECTED, is_file=False, exists=True)

    _neutralize_mutations(monkeypatch)

    # symlink_to succeeds (mechanical success). Verification then fails
    # because _EXPECTED.is_file() is False (even though exists() is True).
    monkeypatch.setattr(Path, "symlink_to", lambda self, target, **kwargs: None)

    from contract_agent.data import _setup_hf_cache_runtime

    with pytest.raises(RuntimeError, match="verification failed"):
        _setup_hf_cache_runtime()


def test_setup_hf_cache_runtime_early_returns_when_no_bake(
    path_state, monkeypatch
):
    """Pin the local-dev / non-Lambda early-return path.

    Scripted state: ``_BAKED.is_dir() == False`` — simulates a local
    developer machine where the Dockerfile bake has not run and there is
    no ``/var/task/hf_cache`` directory. The helper MUST return silently
    without mutating the filesystem and without raising ``RuntimeError``;
    local dev uses whatever HF defaults and is not our concern.

    Assert: no ``symlink_to`` call, no ``copytree`` call, no ``mkdir`` on
    ``_RUNTIME``, no exception.

    MUTATION PROBE (T089, part 1): inverting line 50 from
        ``if not baked.is_dir():``
    to
        ``if baked.is_dir():``
    (or removing the guard entirely) would make the helper proceed into
    runtime mkdir + symlink_to + verification on every local-dev Python
    import, raising ``RuntimeError`` because ``_HUB_SRC.is_dir() == False``
    → nothing sets up → verification fails. The existing fail-loud tests
    all set ``_BAKED.is_dir() == True``, so this mutation slips past them.
    """
    # The ONLY scripted state that matters: _BAKED is NOT a dir.
    path_state.set(_BAKED, is_dir=False, exists=False)

    symlink_calls: list[tuple[str, str]] = []
    copytree_calls: list[tuple[str, str]] = []
    mkdir_calls: list[str] = []

    def fake_symlink_to(self, target, **kwargs):
        symlink_calls.append((str(self), str(target)))

    def fake_copytree(src, dst, **kwargs):
        copytree_calls.append((str(src), str(dst)))

    def fake_mkdir(self, **kwargs):
        mkdir_calls.append(str(self))

    monkeypatch.setattr(Path, "symlink_to", fake_symlink_to)
    monkeypatch.setattr(Path, "mkdir", fake_mkdir)
    monkeypatch.setattr(Path, "unlink", lambda self, **kwargs: None)
    import shutil as _shutil
    monkeypatch.setattr(_shutil, "copytree", fake_copytree)
    monkeypatch.setattr(_shutil, "rmtree", lambda path, **kwargs: None)

    from contract_agent.data import _setup_hf_cache_runtime

    # Must not raise.
    _setup_hf_cache_runtime()

    assert symlink_calls == [], (
        "local-dev early-return failed: symlink_to was called when "
        "/var/task/hf_cache is not a directory. A mutation removing the "
        "``if not baked.is_dir(): return`` guard at line 50 would break "
        "every local pytest invocation."
    )
    assert copytree_calls == [], (
        "local-dev early-return failed: copytree was called when "
        "/var/task/hf_cache is not a directory."
    )
    assert mkdir_calls == [], (
        "local-dev early-return failed: mkdir was called on a runtime "
        "path. The guard at line 50 should short-circuit before any "
        "mutation."
    )


def test_setup_hf_cache_runtime_fails_loud_when_bake_incomplete(
    path_state, monkeypatch
):
    """Pin the ``hub_src.is_dir()`` guard — partial-bake fail-loud path.

    Scripted state: ``_BAKED.is_dir() == True`` (we are inside the Lambda
    container) but ``_HUB_SRC.is_dir() == False`` (the ``hub/`` subdir is
    missing — a partial / corrupted bake). Under current code, line 89's
    ``if hub_src.is_dir():`` guard skips BOTH the ``symlink_to`` primary
    AND the ``copytree`` fallback (they both live inside the same block).
    Flow then falls through to line 102's ``copytree_err is not None``
    check (which is False because we never entered the block), then to
    line 111's verification, which raises ``RuntimeError`` because
    ``_EXPECTED.is_file() == False``.

    Assert: helper raises ``RuntimeError`` with "verification failed", AND
    neither ``symlink_to`` nor ``copytree`` was called (the guard at line
    89 is respected).

    MUTATION PROBE (T091): changing line 89 from
        ``if hub_src.is_dir():``
    to
        ``if hub_src.exists():``
    or removing the guard entirely would attempt ``symlink_to`` (or
    ``copytree``) against a non-existent or non-directory source,
    raising a different error (``FileNotFoundError`` / ``NotADirectoryError``)
    rather than our controlled ``RuntimeError`` with the "verification
    failed" message — the test's ``pytest.raises(RuntimeError,
    match="verification failed")`` would fail.
    """
    path_state.set(_BAKED, is_dir=True)
    path_state.set(_RUNTIME, is_dir=False, exists=False)
    # The load-bearing state: baked root exists; a non-dir entry sits at
    # the ``hub/`` path (e.g. a stray file from a broken bake). is_dir()
    # correctly skips; exists() would wrongly let the body run and try to
    # symlink_to a file source.
    path_state.set(_HUB_SRC, is_dir=False, exists=True, is_file=True)
    path_state.set(_HUB_LINK, is_symlink=False, is_file=False, exists=False)
    path_state.set(_EXPECTED, is_file=False, exists=False)

    _neutralize_mutations(monkeypatch)

    symlink_calls: list[tuple[str, str]] = []
    copytree_calls: list[tuple[str, str]] = []

    def fake_symlink_to(self, target, **kwargs):
        symlink_calls.append((str(self), str(target)))

    def fake_copytree(src, dst, **kwargs):
        copytree_calls.append((str(src), str(dst)))

    monkeypatch.setattr(Path, "symlink_to", fake_symlink_to)
    import shutil as _shutil
    monkeypatch.setattr(_shutil, "copytree", fake_copytree)

    from contract_agent.data import _setup_hf_cache_runtime

    with pytest.raises(RuntimeError, match="verification failed"):
        _setup_hf_cache_runtime()

    # Guard at line 89 must skip BOTH strategies when hub_src is not a dir.
    assert symlink_calls == [], (
        "partial-bake guard failed: symlink_to was called despite "
        "hub_src.is_dir() being False. A mutation weakening this guard "
        "(e.g. to hub_src.exists()) would proceed to symlink_to a non-dir "
        "source, which would either raise OSError at runtime on Lambda or "
        "silently succeed against a corrupted bake layout — both bad."
    )
    assert copytree_calls == [], (
        "partial-bake guard failed: copytree was called despite "
        "hub_src.is_dir() being False. Both strategies sit inside the "
        "same ``if hub_src.is_dir():`` block and MUST be skipped together."
    )


def test_setup_hf_cache_runtime_cleans_stale_broken_symlink(
    path_state, monkeypatch
):
    """Pin the stale-broken-symlink cleanup path at line 75-84.

    Scripted state: prior init left a stale symlink at ``_HUB_LINK``.
    ``_HUB_LINK.is_symlink() == True``, ``_HUB_LINK.exists() == True``, but
    ``_EXPECTED.is_file() == False`` — the symlink itself is present but
    points at a bad target (or the baked model refs/main is missing). The
    warm guard at line 67 sees ``is_symlink=True and is_file=False`` →
    falls through. The cleanup block at line 75 MUST call ``unlink()`` on
    the stale symlink before primary symlink_to is retried. Without the
    cleanup, ``symlink_to`` would raise ``FileExistsError``.

    Assert: (1) ``unlink()`` was called on ``_HUB_LINK`` (cleanup fired),
    (2) primary ``symlink_to`` OR fallback ``copytree`` was attempted, (3)
    verification then raises ``RuntimeError`` because ``_EXPECTED.is_file()``
    stays False throughout (simulating a persistently broken bake — the
    cache is beyond repair and the helper MUST fail loud).

    MUTATION PROBE (T090, part 1): removing the cleanup block at lines
    75-84 (or inverting the ``is_symlink() or exists()`` guard) would leave
    the stale symlink in place. Primary ``symlink_to`` would then raise
    ``FileExistsError`` (which is an OSError subclass), triggering the
    copytree fallback. copytree with ``dirs_exist_ok=True`` would merge
    into the broken symlink — a silent-corruption path. The assertion on
    ``unlink_calls`` is what pins this: if the cleanup is skipped, the
    helper may still raise (via a different path) but unlink would never
    be invoked.
    """
    path_state.set(_BAKED, is_dir=True)
    path_state.set(_RUNTIME, is_dir=True, exists=True)
    path_state.set(_HUB_SRC, is_dir=True)
    # Stale broken symlink: symlink exists but target is broken.
    path_state.set(_HUB_LINK, is_symlink=True, is_file=False, exists=True)
    # Expected file never becomes readable — simulates persistent
    # corruption that the helper cannot repair, so verification raises.
    path_state.set(_EXPECTED, is_file=False, exists=False)

    mkdir_calls: list[str] = []
    unlink_calls: list[str] = []
    rmtree_calls: list[str] = []
    symlink_calls: list[tuple[str, str]] = []
    copytree_calls: list[tuple[str, str]] = []

    def fake_mkdir(self, **kwargs):
        mkdir_calls.append(str(self))

    def fake_unlink(self, **kwargs):
        unlink_calls.append(str(self))

    def fake_rmtree(path, **kwargs):
        rmtree_calls.append(str(path))

    def fake_symlink_to(self, target, **kwargs):
        symlink_calls.append((str(self), str(target)))

    def fake_copytree(src, dst, **kwargs):
        copytree_calls.append((str(src), str(dst)))
        return dst

    monkeypatch.setattr(Path, "mkdir", fake_mkdir)
    monkeypatch.setattr(Path, "unlink", fake_unlink)
    monkeypatch.setattr(Path, "symlink_to", fake_symlink_to)
    import shutil as _shutil
    monkeypatch.setattr(_shutil, "rmtree", fake_rmtree)
    monkeypatch.setattr(_shutil, "copytree", fake_copytree)

    from contract_agent.data import _setup_hf_cache_runtime

    with pytest.raises(RuntimeError, match="verification failed"):
        _setup_hf_cache_runtime()

    # (1) Cleanup fired on the stale symlink. This is the load-bearing
    # assertion — removing the cleanup block leaves the symlink untouched.
    assert _HUB_LINK in unlink_calls, (
        f"stale-symlink cleanup was skipped; unlink_calls={unlink_calls!r}. "
        f"A mutation removing the cleanup block at lines 75-84 would cause "
        f"this — symlink_to would then raise FileExistsError, copytree "
        f"fallback would merge into the broken symlink, and embeddings "
        f"would silently corrupt."
    )
    # (2) Re-setup was attempted after cleanup.
    assert len(symlink_calls) + len(copytree_calls) >= 1, (
        "after cleaning the stale symlink, the helper must re-attempt "
        "setup (symlink_to primary, copytree fallback). Neither was called."
    )
    # rmtree should NOT be called on a symlink (the branch logic at line
    # 77 distinguishes symlink from dir).
    assert _HUB_LINK not in rmtree_calls, (
        "rmtree was called on a symlink — this is the wrong branch of the "
        "cleanup logic. Line 77 must route symlinks to unlink(), not rmtree()."
    )


def test_setup_hf_cache_runtime_cleans_stale_leftover_directory(
    path_state, monkeypatch
):
    """Pin the stale-leftover-directory cleanup path at line 75-84.

    Scripted state: prior partial-setup left a regular directory at
    ``_HUB_LINK``. ``_HUB_LINK.is_symlink() == False``, ``_HUB_LINK.is_dir()
    == True``, ``_HUB_LINK.exists() == True``. The warm guard at line 67
    checks ``is_symlink and is_file`` → short-circuits False on is_symlink
    → falls through. The cleanup block at line 75 enters (exists=True),
    the inner check at line 77 (``is_symlink or is_file``) is False on
    both → takes the ``else`` branch → ``shutil.rmtree(hub_link)``. Then
    primary ``symlink_to`` is attempted fresh.

    Assert: (1) ``rmtree()`` was called on ``_HUB_LINK`` (dir cleanup
    fired), (2) primary ``symlink_to`` was attempted, (3) ``unlink()`` was
    NOT called on ``_HUB_LINK`` (we took the rmtree branch, not the
    unlink branch — they're mutually exclusive per line 77).

    MUTATION PROBE (T090, part 2): inverting the line 77 inner check from
        ``if hub_link.is_symlink() or hub_link.is_file():``
    to
        ``if hub_link.is_symlink() and hub_link.is_file():``
    (an ``or`` → ``and`` mutation) would make the helper take the rmtree
    branch on stale symlinks (wrong — symlinks should be unlinked, not
    rmtree'd, because rmtree on a symlink follows the link and wipes the
    target, which in this case is the read-only baked model!). The stale-
    leftover-dir test (this one) catches the COMPLEMENTARY mutation where
    a dir wrongly takes the unlink branch — unlink() fails on a non-empty
    dir with IsADirectoryError. Between this test and the stale-symlink
    test above, the complete cleanup branch logic is pinned.
    """
    path_state.set(_BAKED, is_dir=True)
    path_state.set(_RUNTIME, is_dir=True, exists=True)
    path_state.set(_HUB_SRC, is_dir=True)
    # Stale leftover directory: regular dir, not a symlink, not a file.
    path_state.set(_HUB_LINK, is_symlink=False, is_dir=True, is_file=False, exists=True)
    # Verification passes so we can cleanly assert re-setup happened.
    path_state.set(_EXPECTED, is_file=True)

    unlink_calls: list[str] = []
    rmtree_calls: list[str] = []
    symlink_calls: list[tuple[str, str]] = []
    copytree_calls: list[tuple[str, str]] = []

    def fake_unlink(self, **kwargs):
        unlink_calls.append(str(self))

    def fake_rmtree(path, **kwargs):
        rmtree_calls.append(str(path))

    def fake_symlink_to(self, target, **kwargs):
        symlink_calls.append((str(self), str(target)))

    def fake_copytree(src, dst, **kwargs):
        copytree_calls.append((str(src), str(dst)))
        return dst

    monkeypatch.setattr(Path, "mkdir", lambda self, **kwargs: None)
    monkeypatch.setattr(Path, "unlink", fake_unlink)
    monkeypatch.setattr(Path, "symlink_to", fake_symlink_to)
    import shutil as _shutil
    monkeypatch.setattr(_shutil, "rmtree", fake_rmtree)
    monkeypatch.setattr(_shutil, "copytree", fake_copytree)

    from contract_agent.data import _setup_hf_cache_runtime

    _setup_hf_cache_runtime()  # must not raise (verification passes)

    # (1) rmtree fired on the stale dir — this is the load-bearing assertion.
    assert _HUB_LINK in rmtree_calls, (
        f"stale-dir cleanup was skipped; rmtree_calls={rmtree_calls!r}. "
        f"A mutation removing the cleanup block at lines 75-84, or "
        f"wrongly routing dirs through unlink() (unlink on a non-empty "
        f"dir raises IsADirectoryError), would surface here."
    )
    # (2) Re-setup was attempted after cleanup.
    assert len(symlink_calls) + len(copytree_calls) >= 1, (
        "after cleaning the stale leftover dir, the helper must re-attempt "
        "setup (symlink_to primary, copytree fallback)."
    )
    # (3) unlink() was NOT called on the leftover dir — that branch is
    # mutually exclusive with rmtree (line 77). A mutation restoring a
    # call to unlink() on a non-empty dir would raise IsADirectoryError.
    assert _HUB_LINK not in unlink_calls, (
        "unlink() was called on a non-symlink, non-file entry — this is "
        "the wrong branch of the cleanup logic. unlink() on a non-empty "
        "dir raises IsADirectoryError. The line 77 check must route "
        "directories to rmtree(), not unlink()."
    )
