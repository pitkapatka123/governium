"""
Sprint 2 W1 — design-001 sub-decision A/B + design-002 + design-005 §H.

Tests for `contract_agent.llm_client.build_strands_model()` — the
killswitch-aware factory that returns a Strands `Model` subclass
instance bound to the active provider.

Lock invariants:
  - LLM_PROVIDER=bedrock → BedrockModel with model_id == config.MAIN_MODEL
    AND region_name == "eu-central-1" (literal — DEC-037 caveat 1).
  - LLM_PROVIDER=anthropic → AnthropicModel with model_id ==
    config.MAIN_MODEL_ANTHROPIC AND api_key threaded through client_args.
  - LLM_PROVIDER=banana / "" / None → ValueError (design-001 §B fail-closed
    posture upgrade vs the legacy implicit `else` branch).
  - Region literal `"eu-central-1"` at construction (design-002 §C
    Pass-2 P3 T08 — runtime-attribute readback layer).
  - Guardrail env-var presence flips construction kwargs only when both
    BEDROCK_GUARDRAIL_ID and BEDROCK_GUARDRAIL_VERSION are populated
    (design-005 §C).

Lower bound per design-006 §F table: ≥ 6 tests. This file delivers 8 +
3 Pass-3 negative tests for the AST walker (T01 closure).
"""
import ast
from pathlib import Path
from unittest.mock import patch

import pytest

from contract_agent import config


# ----------------------------------------------------------------------
# AST walker helper — shared by the positive grep regression test and
# the Pass-3 negative tests (T01 closure).
#
# A construction-site record is a tuple:
#   (relative_path: str, lineno: int,
#    has_literal_eu_central_1: bool,
#    forbidden_kwargs_present: list[str])
# ----------------------------------------------------------------------
def _walk_for_bedrock_construction_sites(
    tree: ast.AST, relative_path: str
) -> list[tuple[str, int, bool, list[str]]]:
    """Walk an AST and return BedrockModel(...) construction-site records.

    For every `BedrockModel(...)` ast.Call node (matched either as an
    ast.Name or as an ast.Attribute with attr "BedrockModel"), inspect
    its keyword arguments and produce a 4-tuple:

      (relative_path, lineno, has_literal_eu_central_1,
       forbidden_kwargs_present)

    where `has_literal_eu_central_1` is True iff a kwarg
    `region_name="eu-central-1"` (literal-string ast.Constant) is
    present, and `forbidden_kwargs_present` lists any of
    {"endpoint_url", "boto_session"} kwargs encountered.

    This helper is the SHARED logic invoked by both the positive
    grep-regression test (which scans real production code under
    contract_agent/ and asserts zero offenders) and the Pass-3
    negative tests (which synthesize an AST with offender kwargs and
    assert the helper detects them). The factoring is the T01 fix
    locking the walker against silent neutering — if a future refactor
    typoes the kwarg-name comparison or short-circuits the loop, the
    parameterized negative tests fail loud, while the positive test
    alone would silently keep passing on green production code.
    """
    sites: list[tuple[str, int, bool, list[str]]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        # Match either `BedrockModel(...)` or
        # `<module>.BedrockModel(...)` — both call shapes are
        # legitimate. The AST `func` is either ast.Name with
        # id "BedrockModel" or ast.Attribute with attr
        # "BedrockModel".
        target_name: str | None = None
        if isinstance(node.func, ast.Name):
            target_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            target_name = node.func.attr
        if target_name != "BedrockModel":
            continue
        # Inspect kwargs at this construction site.
        has_literal_eu_central_1 = False
        forbidden_kwargs_present: list[str] = []
        for kw in node.keywords:
            if kw.arg == "region_name":
                if isinstance(kw.value, ast.Constant) and kw.value.value == "eu-central-1":
                    has_literal_eu_central_1 = True
            elif kw.arg in ("endpoint_url", "boto_session"):
                # F04 — these kwargs are forbidden at every
                # construction site because either could
                # silently bypass the region_name pin.
                forbidden_kwargs_present.append(kw.arg)
        sites.append((
            relative_path,
            node.lineno,
            has_literal_eu_central_1,
            forbidden_kwargs_present,
        ))
    return sites


class TestStrandsFactoryBranching:
    """design-001 sub-decision A/B — provider selection + fail-closed."""

    def test_bedrock_branch_returns_bedrock_model(self, monkeypatch):
        """LLM_PROVIDER=bedrock returns BedrockModel with model_id and
        region_name from config (DEC-037 caveat 1)."""
        from strands.models.bedrock import BedrockModel
        from contract_agent import llm_client
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_ID", "")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_VERSION", "")
        model = llm_client.build_strands_model()
        assert isinstance(model, BedrockModel)
        # Strands stores constructor config in self.config (TypedDict).
        # See strands/models/bedrock.py:154 for BedrockConfig definition.
        assert model.config["model_id"] == config.MAIN_MODEL
        # Runtime-attribute readback: the boto3 client's resolved region
        # MUST equal "eu-central-1" — design-002 §C Pass-2 P3 T08
        # ("the construction-site grep passes but Strands' constructor
        # silently rewrites the region kwarg" — independent runtime
        # assertion against the construction-time grep).
        assert model.client.meta.region_name == "eu-central-1"

    def test_bedrock_model_id_literal_eu_inference_profile(self, monkeypatch):
        """F04 lock-in (Pass-2): assert model_id is the LITERAL string
        of the deployed EU cross-region inference profile.

        The previous-only-test compared `model.config["model_id"] ==
        config.MAIN_MODEL`. That relies on Strands' `update_config`
        preserving the constructor-passed `model_id` verbatim — a
        future Strands SDK upgrade could legitimately rewrite the
        model_id (e.g., to inject region-suffixed defaults), and the
        config-indirected assertion would silently pass even though
        the deployed model_id had drifted.

        Pass-1 finding F04: lock the LITERAL value here. If
        `config.MAIN_MODEL` ever changes to a non-EU model id (e.g.
        a US inference profile, or the model_id format ever drops
        the `eu.` prefix), this test fails loudly. The assertion is
        the literal because the literal is what regulators audit
        for Schrems II / GDPR Art.44–46 compliance.

        If a future Opus/Sonnet generation legitimately bumps the
        deployed model_id, update BOTH this literal AND
        `config.MAIN_MODEL` together — the literal forces the bump
        to be a conscious, code-review-visible decision.
        """
        from contract_agent import llm_client
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_ID", "")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_VERSION", "")
        model = llm_client.build_strands_model()
        # The literal MUST match what is deployed today.
        assert model.config["model_id"] == "eu.anthropic.claude-opus-4-6-v1", (
            f"Bedrock model_id drift detected. Expected literal "
            f"'eu.anthropic.claude-opus-4-6-v1' (DEC-037 EU cross-region "
            f"inference profile, Schrems II/GDPR Art.44–46 audit anchor). "
            f"Got: {model.config['model_id']!r}. If a legitimate "
            f"generation bump intends this drift, update BOTH this "
            f"test literal AND config.MAIN_MODEL together."
        )
        # Defense-in-depth: also assert it starts with the EU prefix.
        # A future model bump that legitimately renames the profile
        # but stays in EU would only fail the literal assertion above
        # — the prefix gate adds an explicit semantic check.
        assert model.config["model_id"].startswith("eu."), (
            f"DEC-037 caveat 1: model_id must start with 'eu.' "
            f"prefix (EU cross-region inference profile). Got: "
            f"{model.config['model_id']!r}"
        )

    def test_anthropic_branch_returns_anthropic_model(self, monkeypatch):
        """LLM_PROVIDER=anthropic returns AnthropicModel with model_id
        and api_key threaded through client_args."""
        from strands.models.anthropic import AnthropicModel
        from contract_agent import llm_client
        monkeypatch.setattr(config, "LLM_PROVIDER", "anthropic")
        # Mock get_api_key so the dormant-path test does not require
        # a real Anthropic API key in the environment (the mock side-
        # effect verifies the factory called the right config helper).
        with patch.object(config, "get_api_key", return_value="sk-ant-test-fake") as mock_key:
            model = llm_client.build_strands_model()
        assert isinstance(model, AnthropicModel)
        assert model.config["model_id"] == config.MAIN_MODEL_ANTHROPIC
        assert model.config["max_tokens"] == 4096
        # Verify get_api_key was called (the threaded-through path).
        assert mock_key.called

    def test_unrecognized_provider_raises_value_error(self, monkeypatch):
        """LLM_PROVIDER=banana raises ValueError. design-001 sub-decision
        B fail-closed posture upgrade vs the legacy implicit `else`."""
        from contract_agent import llm_client
        monkeypatch.setattr(config, "LLM_PROVIDER", "banana")
        with pytest.raises(ValueError, match="Unrecognized LLM_PROVIDER"):
            llm_client.build_strands_model()

    def test_empty_provider_raises_value_error(self, monkeypatch):
        """LLM_PROVIDER='' raises ValueError. Empty string is one of the
        unrecognized values per design-001 §B (formerly silently fell
        through to Anthropic in the legacy invoke())."""
        from contract_agent import llm_client
        monkeypatch.setattr(config, "LLM_PROVIDER", "")
        with pytest.raises(ValueError, match="Unrecognized LLM_PROVIDER"):
            llm_client.build_strands_model()


class TestStrandsFactoryRegionPinning:
    """design-002 — region pinning at the factory call site."""

    def test_region_literal_at_construction(self, monkeypatch):
        """The bound BedrockModel's boto3 client region MUST be the
        literal 'eu-central-1', not env-var-resolved.

        Test isolates the literal-string requirement against
        AWS_REGION pollution: setting AWS_REGION=us-east-1 in the
        environment must NOT override the literal pin in the factory.
        DEC-037 caveat 1 — Schrems II / GDPR Art.44–46 grep-auditable.
        """
        from contract_agent import llm_client
        monkeypatch.setenv("AWS_REGION", "us-east-1")
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_ID", "")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_VERSION", "")
        model = llm_client.build_strands_model()
        # Even with AWS_REGION=us-east-1 in the env, the literal pin
        # at construction wins. This is the property design-002 §A
        # specifically locks against.
        assert model.client.meta.region_name == "eu-central-1"


class TestStrandsFactoryGuardrails:
    """design-005 sub-decision C — guardrail env-var presence at the
    factory boundary. The Strands BedrockModel SDK reads guardrail_id +
    guardrail_version from self.config and threads them into per-request
    converse_stream guardrailConfig (strands/models/bedrock.py:288-301).
    """

    def test_guardrails_absent_when_env_empty(self, monkeypatch):
        """Both env vars empty → factory returns BedrockModel WITHOUT
        guardrail_* kwargs. The SDK omits guardrailConfig from the
        request body entirely. Audit record stamps 'not_wired'."""
        from contract_agent import llm_client
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_ID", "")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_VERSION", "")
        model = llm_client.build_strands_model()
        # The SDK's BedrockConfig is a TypedDict; absent keys do not
        # appear in self.config. Verify guardrail_id is not set.
        assert "guardrail_id" not in model.config
        assert "guardrail_version" not in model.config

    def test_guardrails_wired_when_both_env_vars_set(self, monkeypatch):
        """Both env vars populated → factory returns BedrockModel WITH
        guardrail_id and guardrail_version in self.config. The SDK then
        threads these into the per-request converse_stream
        guardrailConfig field on every invocation (design-005 §C —
        per-request injection driven by constructor-bound storage)."""
        from contract_agent import llm_client
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_ID", "abcd1234efgh")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_VERSION", "DRAFT")
        model = llm_client.build_strands_model()
        assert model.config.get("guardrail_id") == "abcd1234efgh"
        assert model.config.get("guardrail_version") == "DRAFT"

    def test_guardrails_partial_env_does_not_wire(self, monkeypatch):
        """Only ONE of the two env vars set → no wiring. Both must be
        populated together. Mirrors the SDK's own condition
        `guardrail_id AND guardrail_version` (bedrock.py:299)."""
        from contract_agent import llm_client
        monkeypatch.setattr(config, "LLM_PROVIDER", "bedrock")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_ID", "abcd1234efgh")
        monkeypatch.setattr(config, "BEDROCK_GUARDRAIL_VERSION", "")
        model = llm_client.build_strands_model()
        assert "guardrail_id" not in model.config
        assert "guardrail_version" not in model.config


class TestRegionConstructionGrepRegression:
    """design-002 sub-decision C grep regression: every BedrockModel(...)
    construction site under contract_agent/ MUST carry the literal
    `region_name="eu-central-1"` kwarg. A regulator audit can run the
    same grep visually; this test runs it programmatically.
    """

    def test_grep_regression_eu_central_1_at_every_construction(self):
        """Walk contract_agent/ for ACTUAL BedrockModel(...) call-site
        AST nodes and verify every one:
          (a) passes the literal kwarg `region_name="eu-central-1"`,
          (b) does NOT pass `endpoint_url=...`,
          (c) does NOT pass `boto_session=...`.

        AST-based detection is more reliable than regex — comments and
        docstring mentions of `BedrockModel(...)` (e.g., the factory's
        own docstring) do not count as construction sites. Only real
        ast.Call nodes targeting the BedrockModel name register.

        Catches the class of failure mode where a future refactor
        introduces a second BedrockModel construction site without the
        literal-string region pin. A buggy or env-var-indirected pin
        (e.g., region_name=os.environ.get("AWS_REGION")) silently
        violates DEC-037 in non-Lambda execution contexts.

        Pass-1 finding F04 extension: also lock against the silent
        EU-residency bypass via `endpoint_url=...` (e.g., a future
        refactor that adds `endpoint_url=os.environ.get("BEDROCK_ENDPOINT_URL")`
        for "local testing" would silently divert traffic out of EU
        without changing the region_name kwarg) and
        `boto_session=...` (a pre-built Session can carry a different
        region or endpoint that overrides the constructor's
        region_name argument). Both kwargs are forbidden at every
        construction site; the only sanctioned construction is the
        single factory in `llm_client.build_strands_model`.
        """
        contract_agent_root = Path(__file__).resolve().parent.parent / "contract_agent"
        construction_sites: list[tuple[str, int, bool, list[str]]] = []
        for py_path in contract_agent_root.rglob("*.py"):
            with py_path.open("r", encoding="utf-8") as f:
                source = f.read()
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
            relative_path = py_path.relative_to(contract_agent_root.parent).as_posix()
            # Delegate the per-tree walk to the shared helper. The
            # helper is the same code path the Pass-3 negative tests
            # below exercise on synthesized ASTs — locking the walker
            # against silent neutering (T01).
            construction_sites.extend(
                _walk_for_bedrock_construction_sites(tree, relative_path)
            )

        # design-001's factory is the single anticipated construction
        # site. Test fails fast if zero matches (the factory was
        # accidentally renamed / moved out of scope).
        assert len(construction_sites) >= 1, (
            "Expected at least one BedrockModel(...) construction site "
            "under contract_agent/. Found zero. The factory may have "
            "been moved out of scope; design-002 §B requires a single "
            "factory call site for region pinning."
        )

        # Every construction site MUST have `region_name="eu-central-1"`
        # literal kwarg. The literal-string requirement rejects
        # env-var indirection (design-002 §A).
        region_offenders = [
            f"{path}:{lineno}"
            for path, lineno, ok, _ in construction_sites
            if not ok
        ]
        assert not region_offenders, (
            f"BedrockModel construction site(s) missing literal "
            f"`region_name=\"eu-central-1\"` kwarg. DEC-037 caveat 1 "
            f"(design-002 §A) requires the literal — env-var indirection "
            f"is rejected. Offenders:\n{chr(10).join(region_offenders)}"
        )

        # F04: NO construction site may pass `endpoint_url=` or
        # `boto_session=` — both can silently subvert the region pin.
        forbidden_offenders = [
            f"{path}:{lineno} — forbidden kwargs: {kws}"
            for path, lineno, _, kws in construction_sites
            if kws
        ]
        assert not forbidden_offenders, (
            f"BedrockModel construction site(s) pass forbidden kwargs "
            f"`endpoint_url=` or `boto_session=`. Either kwarg can "
            f"silently divert Bedrock traffic out of eu-central-1, "
            f"violating DEC-037 caveat 1 / Schrems II / GDPR "
            f"Art.44–46. Adding either requires a DEC amendment.\n"
            f"Offenders:\n{chr(10).join(forbidden_offenders)}"
        )


class TestRegionConstructionASTWalkerNegative:
    """Pass-3 T01 closure — negative tests proving the AST walker shared
    by `test_grep_regression_eu_central_1_at_every_construction` actually
    flags forbidden kwargs.

    The positive grep-regression test passes today because production
    code is clean (the single factory in `llm_client.build_strands_model`
    uses the literal `region_name="eu-central-1"` kwarg and no forbidden
    `endpoint_url=` or `boto_session=` kwargs). But that test alone
    proves nothing about the walker's correctness — a typo collapsing
    the forbidden-kwargs tuple to `("endpoint_url",)` only, an
    accidental `if False:` slipped into the inner loop, or a `pass`
    swapped for the offender-append, would silently neuter the walker.
    Production could then add `endpoint_url=...` and the F04 lock would
    be vacuous.

    These negative tests synthesize in-memory ASTs containing
    `BedrockModel(...)` calls with the forbidden kwargs and assert the
    SAME walker reports them as offenders. If a future refactor breaks
    the walker, the parameterized negative tests fail loud while the
    positive test continues to silently pass.

    The bonus `region_name="us-east-1"` test also locks the
    region-pin half of the walker against silent neutering (the
    `has_literal_eu_central_1` branch).
    """

    @pytest.mark.parametrize("forbidden_kwarg", ["endpoint_url", "boto_session"])
    def test_walker_flags_forbidden_kwarg(self, forbidden_kwarg: str) -> None:
        """Walker MUST flag a synthesized BedrockModel(...) call carrying
        endpoint_url= or boto_session= as an offender — proving the
        walker isn't a no-op on these kwargs.

        Parameterised over both forbidden kwargs so a future regression
        that handles only one but not the other is also caught (e.g.
        a typo that collapses the tuple `("endpoint_url", "boto_session")`
        to `("endpoint_url",)` would still pass for endpoint_url but
        fail for boto_session — the parameterization surfaces that).
        """
        src = (
            "from strands.models.bedrock import BedrockModel\n"
            f"m = BedrockModel(model_id='eu.anthropic.claude-opus-4-6-v1', "
            f"region_name='eu-central-1', {forbidden_kwarg}='value')\n"
        )
        tree = ast.parse(src)
        sites = _walk_for_bedrock_construction_sites(tree, "<synthesized>")
        # Walker must produce exactly one site for the synthesized
        # BedrockModel(...) call.
        assert len(sites) == 1, (
            f"AST walker failed to flag the synthesized BedrockModel "
            f"construction site at all — walker may have been "
            f"neutered (Call-node detection broken). Synthesized "
            f"source:\n{src}"
        )
        _path, _lineno, has_literal_eu, forbidden_kwargs_present = sites[0]
        # Region pin is present and correct in the synthesized source —
        # the walker must read the literal kwarg correctly.
        assert has_literal_eu is True, (
            f"AST walker failed to recognise the literal kwarg "
            f"`region_name=\"eu-central-1\"` in the synthesized "
            f"source — walker's region-pin detection may be neutered. "
            f"Synthesized source:\n{src}"
        )
        # CRITICAL — the forbidden kwarg MUST be flagged. This is the
        # T01 lock against silent neutering of the F04 forbidden-kwargs
        # check.
        assert forbidden_kwarg in forbidden_kwargs_present, (
            f"AST walker failed to flag `{forbidden_kwarg}=` as an "
            f"offender. Walker may have been neutered — a typo in the "
            f"forbidden-kwargs tuple, an accidental short-circuit, or "
            f"a swapped `pass` for the offender-append would all cause "
            f"this. The F04 lock against silent EU-residency bypass "
            f"(DEC-037 caveat 1, Schrems II / GDPR Art.44–46) depends "
            f"on this walker being correct. forbidden_kwargs_present="
            f"{forbidden_kwargs_present!r}, synthesized source:\n{src}"
        )

    def test_walker_clean_when_no_forbidden_kwargs(self) -> None:
        """Sanity check: a synthesized BedrockModel(...) call with the
        correct literal `region_name="eu-central-1"` kwarg and NO
        forbidden kwargs produces a site record with `has_literal_eu`
        True and empty `forbidden_kwargs_present`.

        Pairs with the parameterized negative test above to prove the
        walker discriminates: forbidden kwargs flagged, clean
        construction not flagged. A bug that always returns the same
        offenders list (e.g. a hard-coded `["endpoint_url"]` for
        debugging that escaped) would fail this clean-case test.
        """
        src = (
            "from strands.models.bedrock import BedrockModel\n"
            "m = BedrockModel(model_id='eu.anthropic.claude-opus-4-6-v1', "
            "region_name='eu-central-1')\n"
        )
        tree = ast.parse(src)
        sites = _walk_for_bedrock_construction_sites(tree, "<synthesized>")
        assert len(sites) == 1
        _, _, has_literal_eu, forbidden_kwargs_present = sites[0]
        assert has_literal_eu is True
        assert forbidden_kwargs_present == [], (
            f"Walker flagged forbidden kwargs on a clean BedrockModel "
            f"construction. Synthesized source:\n{src}\n"
            f"forbidden_kwargs_present={forbidden_kwargs_present!r}"
        )

    def test_walker_flags_wrong_region_literal(self) -> None:
        """Bonus negative test: a synthesized BedrockModel(...) call
        with the WRONG region literal (`region_name="us-east-1"`) MUST
        produce a site record with `has_literal_eu_central_1=False`,
        proving the region-pin half of the walker isn't neutered.

        If a future refactor accidentally short-circuits the literal
        comparison (e.g. `if kw.arg == "region_name": has_literal_eu_central_1 = True`
        without checking the value), the positive grep-regression test
        on green production code would silently pass while the wall
        was vacuous. This test fails loud in that scenario.
        """
        src = (
            "from strands.models.bedrock import BedrockModel\n"
            "m = BedrockModel(model_id='eu.anthropic.claude-opus-4-6-v1', "
            "region_name='us-east-1')\n"
        )
        tree = ast.parse(src)
        sites = _walk_for_bedrock_construction_sites(tree, "<synthesized>")
        assert len(sites) == 1
        _, _, has_literal_eu, _ = sites[0]
        assert has_literal_eu is False, (
            f"AST walker incorrectly recognised `region_name=\"us-east-1\"` "
            f"as the EU-central-1 literal — walker's value-equality check "
            f"may be neutered. The DEC-037 caveat 1 lock depends on "
            f"this comparison being exact. Synthesized source:\n{src}"
        )
