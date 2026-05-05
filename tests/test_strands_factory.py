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

Lower bound per design-006 §F table: ≥ 6 tests. This file delivers 8.
"""
from unittest.mock import patch

import pytest

from contract_agent import config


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
        AST nodes and verify every one passes the literal kwarg
        `region_name="eu-central-1"`.

        AST-based detection is more reliable than regex — comments and
        docstring mentions of `BedrockModel(...)` (e.g., the factory's
        own docstring) do not count as construction sites. Only real
        ast.Call nodes targeting the BedrockModel name register.

        Catches the class of failure mode where a future refactor
        introduces a second BedrockModel construction site without the
        literal-string region pin. A buggy or env-var-indirected pin
        (e.g., region_name=os.environ.get("AWS_REGION")) silently
        violates DEC-037 in non-Lambda execution contexts.
        """
        import ast
        from pathlib import Path
        contract_agent_root = Path(__file__).resolve().parent.parent / "contract_agent"
        construction_sites = []
        for py_path in contract_agent_root.rglob("*.py"):
            with py_path.open("r", encoding="utf-8") as f:
                source = f.read()
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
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
                # Inspect kwargs for region_name="eu-central-1".
                has_literal_eu_central_1 = False
                for kw in node.keywords:
                    if kw.arg != "region_name":
                        continue
                    if isinstance(kw.value, ast.Constant) and kw.value.value == "eu-central-1":
                        has_literal_eu_central_1 = True
                        break
                construction_sites.append((
                    py_path.relative_to(contract_agent_root.parent).as_posix(),
                    node.lineno,
                    has_literal_eu_central_1,
                ))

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
        offenders = [
            f"{path}:{lineno}"
            for path, lineno, ok in construction_sites
            if not ok
        ]
        assert not offenders, (
            f"BedrockModel construction site(s) missing literal "
            f"`region_name=\"eu-central-1\"` kwarg. DEC-037 caveat 1 "
            f"(design-002 §A) requires the literal — env-var indirection "
            f"is rejected. Offenders:\n{chr(10).join(offenders)}"
        )
