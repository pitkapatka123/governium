"""
Tests for agent.py zero-search hard block and empty-message sanitization.

Run from project root:
    python -m pytest tests/test_agent_guards.py -v

What these tests verify:
    - Zero-search block: substantive contract queries without searches are blocked (task #28,62)
    - Greeting exemption: casual messages pass without searches
    - Keyword detection: EN and BG contract terms trigger the block
    - Empty message guard: empty/whitespace input returns early without API call
    - Message sanitization: corrupt messages are stripped before API calls
    - Sanitization in save_session: both LocalStore and DynamoStore strip empty messages
    - Search cap: search_contract removed from tools after MAX_SEARCHES calls
"""

import json
import pytest
from unittest.mock import patch, MagicMock

from contract_agent.agent import (
    _is_greeting,
    _sanitize_messages,
    _get_tools_for_call,
    _extract_tools_called,
    _extract_tier,
    _ZERO_SEARCH_ERROR,
    MAX_SEARCHES,
    TOOL_DEFINITIONS,
    _KEYWORDS_EN,
    _KEYWORDS_BG,
    handle_message,
)


def _mock_dict_text_response(text: str, stop_reason: str = "end_turn") -> dict:
    """Build an Anthropic-format response dict with a single text block.

    After the ADR #15 Bedrock migration, llm_client.invoke() returns a
    raw Anthropic-format dict. The agent's content-block walkers use
    _block_get() which understands both dict and attribute access, so
    tests can use either shape — but dict fixtures more closely match
    production wire data coming back from Bedrock's invoke_model.
    """
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "eu.anthropic.claude-opus-4-6-v1",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 20},
    }


# =============================================================
# Zero-search hard block
# =============================================================

class TestZeroSearchBlock:
    """Tests for the zero-search hard block (whitepaper #28,62; ADR #6)."""

    @patch("contract_agent.agent.llm_client.invoke")
    def test_contract_query_blocked_without_searches(self, mock_invoke):
        """A substantive contract query that produces zero search_contract
        calls must be blocked. Contract (ADR #6): using Claude's trained
        contract-standard knowledge instead of the client's actual contract
        documents is a compliance violation. The model's response is
        discarded and replaced with a bilingual error.

        After ADR #15 the LLM call goes through llm_client.invoke() which
        returns an Anthropic-format dict. The fixture matches that shape.
        """
        mock_invoke.return_value = _mock_dict_text_response("Sub-Clause 20.2.1 requires...")

        response_text, _, metadata = handle_message(
            "What is the deadline for Sub-Clause 20.2.1?",
            [],
            MagicMock(),  # data_source
        )

        assert _ZERO_SEARCH_ERROR in response_text
        assert "Sub-Clause 20.2.1 requires" not in response_text
        assert isinstance(metadata, dict)

    @patch("contract_agent.agent.llm_client.invoke")
    def test_greeting_allowed_without_searches(self, mock_invoke):
        """A short greeting without contract keywords passes through.
        Contract: greetings don't need document grounding. Blocking them
        would make the agent unusable for casual interaction."""
        mock_invoke.return_value = _mock_dict_text_response("Здравей! Как мога да помогна?")

        response_text, _, metadata = handle_message("Здравей!", [], MagicMock())

        assert _ZERO_SEARCH_ERROR not in response_text
        assert "Здравей" in response_text
        assert isinstance(metadata, dict)

    @patch("contract_agent.agent.llm_client.invoke")
    def test_short_query_with_keyword_is_blocked(self, mock_invoke):
        """'What is clause 20.1?' is under 50 chars but contains 'clause'.
        Contract: keyword presence overrides the length exemption."""
        mock_invoke.return_value = _mock_dict_text_response("Clause 20.1 covers...")

        response_text, _, metadata = handle_message("What is clause 20.1?", [], MagicMock())

        assert _ZERO_SEARCH_ERROR in response_text

    @patch("contract_agent.agent.llm_client.invoke")
    def test_bulgarian_keyword_triggers_block(self, mock_invoke):
        """A message containing 'претенция' (claim) is blocked without searches.
        Contract: keyword detection must work for both EN and BG."""
        mock_invoke.return_value = _mock_dict_text_response("За претенцията...")

        response_text, _, metadata = handle_message("Какъв е срокът за претенция?", [], MagicMock())

        assert _ZERO_SEARCH_ERROR in response_text


# =============================================================
# Greeting detection
# =============================================================

class TestGreetingDetection:
    """Tests for _is_greeting() — the narrow exemption from zero-search block."""

    def test_short_greeting_is_greeting(self):
        """A simple hello is a greeting."""
        assert _is_greeting("Здравей!") is True
        assert _is_greeting("Hello") is True
        assert _is_greeting("Добро утро") is True

    def test_long_message_is_not_greeting(self):
        """Messages over 50 chars are never greetings, even without keywords.
        Contract: substantive queries tend to be longer than greetings."""
        long_msg = "Добро утро, как сте днес, надявам се всичко е наред с вас и екипа"
        assert len(long_msg) >= 50
        assert _is_greeting(long_msg) is False

    def test_keyword_overrides_length(self):
        """Short messages with contract keywords are NOT greetings."""
        assert _is_greeting("clause 20") is False
        assert _is_greeting("What about the contract?") is False
        assert _is_greeting("претенция") is False
        assert _is_greeting("подклауза 8.5") is False

    def test_keyword_lists_are_comprehensive(self):
        """Both EN and BG keyword sets must have entries.
        Contract: the agent handles bilingual queries."""
        assert len(_KEYWORDS_EN) > 20
        assert len(_KEYWORDS_BG) > 20

    def test_case_insensitive_keyword_match(self):
        """Substantive contract queries are not greetings regardless of case."""
        assert _is_greeting("contract question") is False
        assert _is_greeting("Clause 20.1") is False
        assert _is_greeting("Подклауза") is False

    def test_fidic_alone_is_not_greeting(self):
        """Single-word 'fidic' must be classified as NON-greeting so the
        zero-search hard block fires.

        Contract (DEC-019 defense-in-depth): the zero-search block is the
        code-level wall that prevents the model from answering contract
        questions without grounding in the client's ingested documents.
        If a bare 'fidic' query slipped past the greeting filter, the
        block would not fire and the model could respond conversationally
        from its training knowledge — exactly what DEC-019 forbids.

        'fidic' and 'фидик' are therefore kept in the internal keyword
        lists (_KEYWORDS_EN / _KEYWORDS_BG) despite the broader de-FIDIC
        content strip. See contract_agent/agent.py comment above
        _KEYWORDS_EN for the full rationale and the wall allowlist
        entry."""
        assert _is_greeting("fidic") is False
        assert _is_greeting("FIDIC") is False
        assert _is_greeting("Fidic") is False
        assert _is_greeting("фидик") is False
        assert _is_greeting("ФИДИК") is False


# =============================================================
# Empty message guard
# =============================================================

class TestEmptyMessageGuard:
    """Tests for early return on empty/whitespace user messages."""

    def test_empty_string_returns_early(self):
        """Empty string must return prompt without calling the API.
        Contract: Anthropic API rejects empty user messages with 400."""
        response_text, messages, metadata = handle_message("", [], MagicMock())
        assert "Моля, въведете" in response_text
        assert isinstance(metadata, dict)

    def test_whitespace_only_returns_early(self):
        """Whitespace-only input must return prompt without calling the API."""
        response_text, messages, metadata = handle_message("   \n\t  ", [], MagicMock())
        assert "Моля, въведете" in response_text

    def test_none_returns_early(self):
        """None input must return prompt without calling the API."""
        response_text, messages, metadata = handle_message(None, [], MagicMock())
        assert "Моля, въведете" in response_text


# =============================================================
# Message sanitization
# =============================================================

class TestMessageSanitization:
    """Tests for _sanitize_messages() — prevents Anthropic API 400 errors."""

    def test_removes_empty_string_content(self):
        """Messages with content='' are stripped.
        Contract: Anthropic API rejects 'user messages must have non-empty content'."""
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": "world"},
        ]
        cleaned = _sanitize_messages(messages)
        assert len(cleaned) == 2
        assert cleaned[0]["content"] == "hello"
        assert cleaned[1]["content"] == "world"

    def test_removes_none_content(self):
        """Messages with content=None are stripped."""
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "user", "content": None},
        ]
        cleaned = _sanitize_messages(messages)
        assert len(cleaned) == 1

    def test_removes_empty_list_content(self):
        """Messages with content=[] are stripped."""
        messages = [
            {"role": "user", "content": []},
            {"role": "user", "content": "hello"},
        ]
        cleaned = _sanitize_messages(messages)
        assert len(cleaned) == 1
        assert cleaned[0]["content"] == "hello"

    def test_removes_empty_text_block_list(self):
        """Messages with content=[{'type':'text','text':''}] are stripped."""
        messages = [
            {"role": "user", "content": [{"type": "text", "text": ""}]},
            {"role": "user", "content": "valid message"},
        ]
        cleaned = _sanitize_messages(messages)
        assert len(cleaned) == 1
        assert cleaned[0]["content"] == "valid message"

    def test_preserves_valid_messages(self):
        """Valid messages with real content are NOT removed."""
        messages = [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": [{"type": "text", "text": "follow-up"}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "123", "content": "result"}
            ]},
        ]
        cleaned = _sanitize_messages(messages)
        assert len(cleaned) == 4

    def test_preserves_tool_result_blocks(self):
        """Tool result messages with actual content survive sanitization."""
        messages = [
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "abc", "content": '{"results":[]}'}
            ]},
        ]
        cleaned = _sanitize_messages(messages)
        assert len(cleaned) == 1


# =============================================================
# Store sanitization
# =============================================================

class TestStoreSanitization:
    """Tests for empty-message stripping in save_session."""

    def test_local_store_strips_empty_messages(self, tmp_path, monkeypatch):
        """LocalStore.save_session must strip empty messages before writing.
        Contract: prevents corrupt sessions from accumulating on disk.
        T03-TQ: monkeypatch STORE_DIR to tmp_path so cleanup is automatic
        via pytest -- no manual os.remove that could skip on assertion failure."""
        import contract_agent.state.local_store as ls_mod
        monkeypatch.setattr(ls_mod, "STORE_DIR", str(tmp_path))

        store = ls_mod.LocalStore()
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": "world"},
        ]
        store.save_session("test-sanitize", messages)
        loaded = store.load_session("test-sanitize")

        # The empty assistant message should have been stripped
        assert len(loaded) == 2
        assert loaded[0]["content"] == "hello"
        assert loaded[1]["content"] == "world"


# =============================================================
# Search cap (MAX_SEARCHES=4)
# =============================================================

class TestSearchCap:
    """Tests for the code-level search_contract cap.

    WHY: Without a cap, the model can call search_contract 8-18 times per
    query, sending the full growing context back to the API each time.
    At Opus pricing this compounds from ~$3 to ~$6+ per session.
    4 searches is the design sweet spot: direct hit, broader context,
    scope check, cross-reference.
    """

    def _make_messages_with_n_searches(self, n):
        """Build a messages list simulating n search_contract tool calls."""
        messages = [{"role": "user", "content": "test query"}]
        for i in range(n):
            # Simulate assistant calling search_contract
            mock_block = MagicMock()
            mock_block.name = "search_contract"
            mock_block.type = "tool_use"
            messages.append({"role": "assistant", "content": [mock_block]})
            # Simulate tool result
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": f"id_{i}", "content": "{}"}
            ]})
        return messages

    def test_search_contract_removed_after_max_searches(self):
        """After MAX_SEARCHES calls, search_contract must not be in the tool list.
        Contract: code-level enforcement — the model physically cannot call
        search_contract a 5th time because the tool definition is removed."""
        messages = self._make_messages_with_n_searches(MAX_SEARCHES)
        tools = _get_tools_for_call(messages)
        tool_names = [t["name"] for t in tools]
        assert "search_contract" not in tool_names

    def test_other_tools_remain_after_search_cap(self):
        """determine_procedure, calculate_deadline, generate_notice must remain
        available even after the search cap is hit.
        Contract: the cap only affects search_contract — other tools are
        needed for event workflows and notice generation."""
        messages = self._make_messages_with_n_searches(MAX_SEARCHES)
        tools = _get_tools_for_call(messages)
        tool_names = [t["name"] for t in tools]
        assert "determine_procedure" in tool_names
        assert "calculate_deadline" in tool_names
        assert "generate_notice" in tool_names

    def test_search_contract_available_below_cap(self):
        """Before hitting the cap, search_contract must still be available."""
        messages = self._make_messages_with_n_searches(MAX_SEARCHES - 1)
        tools = _get_tools_for_call(messages)
        tool_names = [t["name"] for t in tools]
        assert "search_contract" in tool_names

    def test_all_tools_available_with_zero_searches(self):
        """With no searches yet, all 4 always-available tools must be
        returned. Restored the old structural invariants (T06+T07):
        TOOL_DEFINITIONS has exactly 5 entries, every entry has a
        non-empty description and input_schema, the 5th is the gated
        external search tool.

        Phase C note: TOOL_DEFINITIONS has 5 entries (the 5th is
        search_external_case_law, DEC-047). That fifth entry is GATED by
        _should_offer_external_search and is dropped from the returned
        list unless (a) >=2 search_contract calls with LOW/NONE
        confidence, (b) the user message contains case-law keywords,
        and (c) the master + per-provider killswitches are on. A bare
        "hello" message fails (b) so the gate filters the external
        tool out — the other 4 always-available tools remain.
        """
        messages = [{"role": "user", "content": "hello"}]
        tools = _get_tools_for_call(messages)
        tool_names = {t["name"] for t in tools}
        assert "determine_procedure" in tool_names
        assert "calculate_deadline" in tool_names
        assert "generate_notice" in tool_names
        assert "search_contract" in tool_names
        # Gated tool is dropped — the message is not a case-law question.
        assert "search_external_case_law" not in tool_names
        assert len(tools) == 4

        # Structural invariants (restored from old coverage per P1-9
        # audit fix T06+T07). These catch a regression where
        # TOOL_DEFINITIONS was emptied or half-populated.
        assert len(TOOL_DEFINITIONS) == 5, (
            "TOOL_DEFINITIONS must contain exactly 5 entries. "
            "If this fails, a tool was added or removed without "
            "updating the test."
        )
        assert {t["name"] for t in TOOL_DEFINITIONS} == {
            "determine_procedure",
            "calculate_deadline",
            "generate_notice",
            "search_contract",
            "search_external_case_law",
        }
        # Every entry has a non-empty description and input_schema.
        for tool in TOOL_DEFINITIONS:
            assert tool.get("description", "").strip(), (
                f"{tool['name']} missing description"
            )
            assert tool.get("input_schema"), (
                f"{tool['name']} missing input_schema"
            )


def _build_messages_with_n_low_confidence_searches(n: int) -> list:
    """Helper for the P1-9 reachability test. Builds a messages list
    that simulates n search_contract tool_use blocks on the assistant
    side, each paired with a LOW-confidence tool_result so the
    escalation gate's _max_confidence_seen() walker sees the LOW
    signal."""
    messages = [{"role": "user", "content": "case-law precedent question"}]
    for i in range(n):
        tu_id = f"srch_{i}"
        messages.append({
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": tu_id,
                    "name": "search_contract",
                    "input": {"query": f"q{i}"},
                },
            ],
        })
        messages.append({
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tu_id,
                    "content": json.dumps({
                        "results": [{"text": "snippet", "source": "doc.pdf"}],
                        "confidence": "LOW",
                        "result_count": 1,
                    }),
                },
            ],
        })
    return messages


class TestExternalSearchReachability:
    """P1-9 audit fix — T06+T07 reachability.

    The 5th tool (search_external_case_law) is not dead code. Under
    the right preconditions (>=2 LOW searches + case-law keywords +
    killswitches on) the gate opens and the tool is exposed in the
    tool list. If a future refactor kills this path, the gate-open
    tests below catch it before production."""

    @patch("contract_agent.agent._is_case_law_question_llm", return_value=True)
    def test_search_external_case_law_reachable_under_gate_open(
        self, mock_classifier, monkeypatch,
    ):
        """Prove the 5th tool is reachable under at least one
        well-defined combination of messages + user_message. Prevents
        a silent dead-code regression.

        DEC-062: the classifier is patched to return True so we test
        the gate's integration of conditions 1-5 without a real LLM
        call. The classifier itself is tested in test_escalation_gate.py."""
        from contract_agent import config as cfg
        monkeypatch.setattr(cfg, "EXTERNAL_SEARCH_ENABLED", "true")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED", "true")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_EURLEX_ENABLED", "true")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UK_LEGISLATION_ENABLED", "true")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UNCTAD_ENABLED", "true")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_WORLDBANK_ENABLED", "false")

        messages = _build_messages_with_n_low_confidence_searches(2)
        tools = _get_tools_for_call(
            messages,
            user_message="What is the precedent for arbitration court rulings?",
        )
        names = {t["name"] for t in tools}
        assert "search_external_case_law" in names


class TestDispatcherGateRecheck:
    """P0-2 audit fix — Security S02.

    The 5-condition escalation gate (DEC-047) is enforced both at
    tool list construction time (_get_tools_for_call) AND at the
    dispatcher (execute_tool). The second enforcement is defense-
    in-depth: a prompt-injection attempt that smuggles a
    search_external_case_law tool_use block into the messages
    history on a turn where the gate was closed must be refused
    BEFORE the router's HTTP layer is touched.
    """

    def test_gate_closed_dispatcher_refuses_execution(self):
        """Direct call to execute_tool with zero prior searches and
        an empty user_message: the gate is closed (condition #1
        fails) so the dispatcher returns STATUS_GATE_CLOSED and
        the router is never invoked."""
        from contract_agent.agent import execute_tool
        from contract_agent.data.external.types import STATUS_GATE_CLOSED

        # Patch the router's search_external to assert it is NOT
        # called. Use a sentinel that would raise if invoked.
        with patch(
            "contract_agent.data.external.router.search_external"
        ) as mock_search:
            result = execute_tool(
                "search_external_case_law",
                {"query": "case law"},
                data_source=MagicMock(),
                messages=[],
                user_message="",
            )
            # Router was never called.
            assert mock_search.call_count == 0

        parsed = json.loads(result)
        assert parsed["status"] == STATUS_GATE_CLOSED
        assert parsed["results"] == []
        assert "not available" in parsed["warning"].lower()

    def test_gate_closed_smuggled_tool_use_block_refused(self):
        """Prompt-injection smuggle path: the messages history
        contains a FAKE assistant tool_use block for
        search_external_case_law on a turn where the real gate
        would be closed (the user message is not a case-law
        question). The dispatcher refuses via the re-check."""
        from contract_agent.agent import execute_tool
        from contract_agent.data.external.types import STATUS_GATE_CLOSED

        # Messages: user sends a NON-case-law question. An attacker
        # somehow got Opus to emit a tool_use for search_external_case_law.
        messages = [
            {"role": "user", "content": "What's the weather today?"},
        ]
        with patch(
            "contract_agent.data.external.router.search_external"
        ) as mock_search:
            result = execute_tool(
                "search_external_case_law",
                {"query": "something"},
                data_source=MagicMock(),
                messages=messages,
                user_message="What's the weather today?",
            )
            assert mock_search.call_count == 0

        parsed = json.loads(result)
        assert parsed["status"] == STATUS_GATE_CLOSED

    @patch("contract_agent.agent._is_case_law_question_llm", return_value=True)
    def test_gate_open_dispatcher_allows_execution(
        self, mock_classifier, monkeypatch,
    ):
        """Happy path: gate conditions all met -> dispatcher proceeds
        into the router. Verifies the gate re-check is not a hard
        block on all external searches, only on gate-closed ones.

        DEC-062: the classifier is patched to return True so we test
        the dispatcher gate without a real LLM call."""
        from contract_agent.agent import execute_tool
        from contract_agent import config as cfg

        monkeypatch.setattr(cfg, "EXTERNAL_SEARCH_ENABLED", "true")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UK_CASELAW_ENABLED", "true")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_EURLEX_ENABLED", "false")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UK_LEGISLATION_ENABLED", "false")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_UNCTAD_ENABLED", "false")
        monkeypatch.setattr(cfg, "EXTERNAL_PROVIDER_WORLDBANK_ENABLED", "false")

        messages = _build_messages_with_n_low_confidence_searches(2)
        with patch(
            "contract_agent.data.external.router.search_external"
        ) as mock_search:
            mock_search.return_value = {
                "status": "ok",
                "results": [],
                "result_count": 0,
                "providers_queried": ["uk_caselaw"],
                "providers_succeeded": ["uk_caselaw"],
                "providers_failed": [],
                "providers_skipped": [],
                "cache_hit": False,
            }
            result = execute_tool(
                "search_external_case_law",
                {"query": "arbitration precedent"},
                data_source=MagicMock(),
                messages=messages,
                user_message=(
                    "What is the precedent for arbitration court rulings?"
                ),
            )
            # Gate open -> router IS called.
            assert mock_search.call_count == 1

        parsed = json.loads(result)
        assert parsed["status"] == "ok"


# =============================================================
# Tool fallback message (Phase 2)
# =============================================================

class TestToolFallbackMessage:
    """Tests for execute_tool_with_retry fallback message wording."""

    @patch("contract_agent.agent.execute_tool", side_effect=Exception("boom"))
    def test_fallback_does_not_suggest_training_knowledge(self, mock_exec):
        """Fallback must NOT suggest using trained contract-standard knowledge.
        Contract (Phase 2, ADR #6): an older fallback said 'Use your trained
        contract-standard knowledge'. The new fallback instructs the model
        to inform the user the search is unavailable and NOT answer from
        its own knowledge."""
        from contract_agent.agent import execute_tool_with_retry
        result = execute_tool_with_retry("search_contract", {"query": "clause 8"}, MagicMock())
        parsed = json.loads(result)
        assert "Do NOT answer from your own knowledge" in parsed["fallback"]
        # Must not leak any brand-specific contract-standard name in the
        # fallback message.
        assert "Silver Book" not in parsed["fallback"]

    @patch("contract_agent.agent.execute_tool", side_effect=Exception("timeout"))
    def test_fallback_tells_user_search_unavailable(self, mock_exec):
        """Fallback must tell the model to inform user the search is unavailable."""
        from contract_agent.agent import execute_tool_with_retry
        result = execute_tool_with_retry("search_contract", {"query": "test"}, MagicMock())
        parsed = json.loads(result)
        assert "unavailable" in parsed["fallback"].lower()


# =============================================================
# _extract_tools_called (Phase 2)
# =============================================================

class TestExtractToolsCalled:
    """Tests for _extract_tools_called — extracts tool names from message history."""

    def test_extracts_tool_names_from_assistant_messages(self):
        """Tool names from assistant content blocks with .name attr are extracted."""
        block1 = MagicMock()
        block1.name = "search_contract"
        block1.type = "tool_use"
        block2 = MagicMock()
        block2.name = "calculate_deadline"
        block2.type = "tool_use"
        messages = [
            {"role": "user", "content": "test"},
            {"role": "assistant", "content": [block1]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": "{}"}]},
            {"role": "assistant", "content": [block2]},
        ]
        result = _extract_tools_called(messages)
        assert result == ["search_contract", "calculate_deadline"]

    def test_returns_empty_list_when_no_tools(self):
        """If no tool_use blocks exist, returns empty list."""
        messages = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "Hi there!"},
        ]
        result = _extract_tools_called(messages)
        assert result == []

    def test_ignores_user_messages(self):
        """Only assistant messages are inspected for tool names."""
        block = MagicMock()
        block.name = "search_contract"
        messages = [
            {"role": "user", "content": [block]},  # should be ignored
        ]
        result = _extract_tools_called(messages)
        assert result == []


# =============================================================
# _extract_tier (Phase 2)
# =============================================================

class TestExtractTier:
    """Tests for _extract_tier — regex extraction of confidence tier."""

    def test_extracts_tier_1(self):
        assert _extract_tier("TIER: 1 — High confidence") == "TIER 1"

    def test_extracts_tier_2(self):
        assert _extract_tier("Some text TIER 2 more text") == "TIER 2"

    def test_extracts_tier_3(self):
        assert _extract_tier("TIER-3") == "TIER 3"

    def test_extracts_tier_4(self):
        assert _extract_tier("Confidence: TIER 4") == "TIER 4"

    def test_returns_empty_when_no_tier(self):
        """Response without a TIER marker returns empty string."""
        assert _extract_tier("No tier information here.") == ""

    def test_case_insensitive(self):
        """Tier extraction is case-insensitive."""
        assert _extract_tier("tier: 2") == "TIER 2"
        assert _extract_tier("Tier 1") == "TIER 1"


# =============================================================
# Metadata in 3-tuple return (Phase 2)
# =============================================================

class TestHandleMessageMetadata:
    """Tests for the metadata dict in handle_message's 3-tuple return."""

    def test_empty_message_returns_metadata_with_prompt_version(self):
        """Empty input returns metadata with prompt_version."""
        _, _, metadata = handle_message("", [], MagicMock())
        assert "prompt_version" in metadata
        assert isinstance(metadata["prompt_version"], str)
        assert len(metadata["prompt_version"]) > 0

    def test_empty_message_metadata_has_all_keys(self):
        """Metadata from empty message guard has tier, tools_called, prompt_version."""
        _, _, metadata = handle_message("", [], MagicMock())
        assert "tier" in metadata
        assert "tools_called" in metadata
        assert "prompt_version" in metadata
        assert metadata["tools_called"] == []

    @patch("contract_agent.agent.llm_client.invoke")
    def test_blocked_response_metadata_has_blocked_tier(self, mock_invoke):
        """Zero-search blocked responses set tier to 'BLOCKED'."""
        mock_invoke.return_value = _mock_dict_text_response("Clause 20 covers...")

        _, _, metadata = handle_message("What is clause 20?", [], MagicMock())
        assert metadata["tier"] == "BLOCKED"


# =============================================================
# Tool input validation (H-01)
# =============================================================

class TestValidateToolInput:
    """Tests for _validate_tool_input — LLM-generated tool input validation."""

    def test_valid_inputs_return_none(self):
        """Valid inputs for all known tools return None (no error)."""
        from contract_agent.agent import _validate_tool_input
        assert _validate_tool_input("calculate_deadline", {"event_date": "2026-01-01", "clause": "20.2.1"}) is None
        assert _validate_tool_input("determine_procedure", {"event_description": "Rain", "event_date": "2026-01-01"}) is None
        assert _validate_tool_input("generate_notice", {"classification": "{}"}) is None
        assert _validate_tool_input("search_contract", {"query": "clause 8"}) is None

    def test_missing_fields_return_error_string(self):
        """Missing required fields return an error message string."""
        from contract_agent.agent import _validate_tool_input
        result = _validate_tool_input("calculate_deadline", {"event_date": "2026-01-01"})
        assert result is not None
        assert "Missing required fields" in result
        assert "clause" in result

    def test_missing_all_fields_returns_error(self):
        """Empty input dict returns error listing all missing fields."""
        from contract_agent.agent import _validate_tool_input
        result = _validate_tool_input("determine_procedure", {})
        assert result is not None
        assert "event_description" in result
        assert "event_date" in result

    def test_unknown_tool_returns_error(self):
        """Unknown tool name returns an error string."""
        from contract_agent.agent import _validate_tool_input
        result = _validate_tool_input("nonexistent_tool", {"foo": "bar"})
        assert result is not None
        assert "Unknown tool" in result
