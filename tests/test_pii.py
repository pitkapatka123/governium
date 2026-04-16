"""
Tests for contract_agent/data/pii.py — PII detection & pseudonymization.

Run from project root:
    python -m pytest tests/test_pii.py -v

What these tests verify:
    - detect_pii finds PERSON entities (spaCy NER, skips if unavailable)
    - detect_pii finds UNIK (10-digit) patterns
    - detect_pii finds phone numbers (BG format)
    - detect_pii finds email addresses
    - detect_pii deduplicates overlapping entities
    - pseudonymize replaces entities with UUID placeholders
    - pseudonymize returns correct mapping
    - pseudonymize with empty entities returns text unchanged
    - detect_language returns "bg" for Cyrillic text, "en" for Latin
    - LocalPiiStore save/get roundtrip
    - LocalPiiStore get_subject_ids returns PERSON UUIDs only
"""

import json
import os

import pytest

from contract_agent.data.pii import (
    detect_pii,
    pseudonymize,
    detect_language,
    LocalPiiStore,
    _UNIK_RE,
    _PHONE_RE,
    _EMAIL_RE,
)


# =============================================================
# detect_pii — spaCy NER (graceful skip if unavailable)
# =============================================================


class TestDetectPiiSpacy:
    """Tests for spaCy-based PERSON entity detection."""

    @staticmethod
    def _spacy_available():
        """Check if spaCy + en_core_web_sm is installed."""
        try:
            import spacy
            spacy.load("en_core_web_sm")
            return True
        except (ImportError, OSError):
            return False

    @pytest.mark.skipif(
        not _spacy_available.__func__(),
        reason="spaCy en_core_web_sm not installed",
    )
    def test_detect_person_entities(self):
        """spaCy NER should detect personal names as PERSON entities.
        Contract: GDPR Art.4 — personal names are PII and must be detected
        before pseudonymization."""
        text = "The engineer John Smith reviewed the claim on Monday."
        entities = detect_pii(text, lang="en")
        person_ents = [e for e in entities if e["label"] == "PERSON"]
        assert len(person_ents) >= 1
        # At least one entity should contain "John Smith" or parts thereof
        person_texts = " ".join(e["text"] for e in person_ents)
        assert "John" in person_texts or "Smith" in person_texts


# =============================================================
# detect_pii — regex patterns (UNIK, PHONE, EMAIL)
# =============================================================


class TestDetectPiiRegex:
    """Tests for regex-based PII entity detection (always available)."""

    def test_detect_unik_10_digit(self, monkeypatch):
        """UNIK regex should find 10-digit Bulgarian personal ID numbers.
        Contract: Bulgarian УНИК numbers are PII per GDPR and must be
        detected regardless of spaCy availability."""
        # Disable spaCy to test regex in isolation
        monkeypatch.setattr("contract_agent.data.pii._get_model", lambda lang="en": None)
        text = "Лицето с УНИК 9201158432 е подписало договора."
        entities = detect_pii(text, lang="bg")
        unik_ents = [e for e in entities if e["label"] == "UNIK"]
        assert len(unik_ents) == 1
        assert unik_ents[0]["text"] == "9201158432"

    def test_detect_phone_bg_format(self, monkeypatch):
        """Phone regex should detect Bulgarian phone numbers (+359 or 0-prefix).
        Contract: phone numbers are PII per GDPR. Bulgarian format starts
        with +359 or 0 followed by operator digits."""
        monkeypatch.setattr("contract_agent.data.pii._get_model", lambda lang="en": None)
        text = "Телефон за контакт: +359 888 123 456 и 0888 765 432."
        entities = detect_pii(text, lang="bg")
        phone_ents = [e for e in entities if e["label"] == "PHONE"]
        assert len(phone_ents) == 2

    def test_detect_email_addresses(self, monkeypatch):
        """Email regex should detect standard email addresses.
        Contract: email addresses are PII per GDPR Art.4."""
        monkeypatch.setattr("contract_agent.data.pii._get_model", lambda lang="en": None)
        text = "Send the notice to engineer@governium.bg and pm@example-project.com."
        entities = detect_pii(text, lang="en")
        email_ents = [e for e in entities if e["label"] == "EMAIL"]
        assert len(email_ents) == 2
        emails = {e["text"] for e in email_ents}
        assert "engineer@governium.bg" in emails
        assert "pm@example-project.com" in emails

    def test_deduplicates_overlapping_entities(self, monkeypatch):
        """Overlapping entities should be deduplicated, keeping the longest.
        Contract: when regex and spaCy both detect the same span, we keep
        only the longest match to avoid double-pseudonymization."""
        monkeypatch.setattr("contract_agent.data.pii._get_model", lambda lang="en": None)
        # Construct text where a 10-digit number inside a phone number could
        # match both UNIK and PHONE patterns. The phone pattern should span
        # wider if the prefix is included.
        text = "Call +359 8881234567 for info."
        entities = detect_pii(text, lang="en")
        # The phone match should subsume any UNIK match at the same position
        # because dedup keeps the entity that starts first and is longest.
        starts = [e["start"] for e in entities]
        # No duplicate start positions
        assert len(starts) == len(set(starts))


# =============================================================
# pseudonymize
# =============================================================


class TestPseudonymize:
    """Tests for entity replacement with UUID placeholders."""

    def test_replaces_entities_with_placeholders(self):
        """pseudonymize should replace entity text with [LABEL_uuid] placeholders.
        Contract: pseudonymized text must not contain original PII."""
        text = "Contact John Doe at john@example.com for details."
        entities = [
            {"text": "John Doe", "label": "PERSON", "start": 8, "end": 16},
            {"text": "john@example.com", "label": "EMAIL", "start": 20, "end": 36},
        ]
        cleaned, mapping = pseudonymize(text, entities)
        assert "John Doe" not in cleaned
        assert "john@example.com" not in cleaned
        assert "[PERSON_" in cleaned
        assert "[EMAIL_" in cleaned

    def test_returns_correct_mapping(self):
        """pseudonymize mapping should link UUIDs to original text and labels.
        Contract: mapping enables GDPR Art.17 erasure — we must be able
        to trace back from UUID to original PII value."""
        text = "Engineer: Ivan Petrov"
        entities = [
            {"text": "Ivan Petrov", "label": "PERSON", "start": 10, "end": 21},
        ]
        cleaned, mapping = pseudonymize(text, entities)
        assert len(mapping) == 1
        assert mapping[0]["original"] == "Ivan Petrov"
        assert mapping[0]["label"] == "PERSON"
        assert len(mapping[0]["uuid"]) == 8  # Short UUID

    def test_empty_entities_returns_unchanged(self):
        """pseudonymize with no entities should return text unchanged.
        Contract: if no PII is detected, text passes through unmodified."""
        text = "This text contains no PII at all."
        cleaned, mapping = pseudonymize(text, [])
        assert cleaned == text
        assert mapping == []


# =============================================================
# detect_language
# =============================================================


class TestDetectLanguage:
    """Tests for multi-script language detection.
    Priority order: Cyrillic > Arabic > CJK > Latin (default).
    Threshold: >30% of non-whitespace characters in a script range."""

    def test_returns_bg_for_cyrillic(self):
        """Text with >30% Cyrillic characters should be detected as Bulgarian.
        Contract: language detection drives PII model selection."""
        text = "Инженерът прегледа документацията за подклауза 8.5."
        assert detect_language(text) == "bg"

    def test_returns_en_for_latin(self):
        """Text with <30% Cyrillic characters should be detected as English.
        Contract: English text uses en_core_web_sm for NER."""
        text = "The engineer reviewed the documentation for Sub-Clause 8.5."
        assert detect_language(text) == "en"

    def test_empty_text_returns_en(self):
        """Empty text should default to English.
        Contract: empty input is an edge case — English is the safe default."""
        assert detect_language("") == "en"

    def test_returns_ar_for_arabic(self):
        """Text with >30% Arabic characters should be detected as Arabic."""
        text = "المهندس راجع الوثائق الخاصة بالعقد"
        assert detect_language(text) == "ar"

    def test_returns_zh_for_chinese(self):
        """Text with >30% CJK characters should be detected as Chinese."""
        text = "工程师审查了合同文件的条款"
        assert detect_language(text) == "zh"

    def test_mixed_text_dominant_script_wins(self):
        """When a text mixes scripts, the dominant one (>30%) wins."""
        # Mostly Arabic with a few English words
        text = "العقد يتضمن شروط clause خاصة"
        assert detect_language(text) == "ar"
        # Mostly Cyrillic with a few English words
        text = "Договорът включва клаузи за deadline"
        assert detect_language(text) == "bg"

    def test_whitespace_only_returns_en(self):
        """Whitespace-only text defaults to English (0 non-ws chars)."""
        assert detect_language("   \t\n  ") == "en"

    def test_none_returns_en(self):
        """None input should default to English."""
        assert detect_language(None) == "en"

    def test_priority_cyrillic_over_arabic(self):
        """When both Cyrillic and Arabic are present above threshold,
        Cyrillic wins due to priority order."""
        # Build a text that has exactly equal proportions -- but that
        # would put both under 50%. Instead test the priority by
        # having >30% Cyrillic chars in a text that also has Arabic.
        # Cyrillic should win because it is checked first.
        text = "ББББББББББ" + "ع" * 3 + "aaa"
        assert detect_language(text) == "bg"


# =============================================================
# LocalPiiStore
# =============================================================


class TestLocalPiiStore:
    """Tests for JSON file-backed PII mapping storage."""

    def test_save_and_get_roundtrip(self, tmp_path):
        """PII mappings saved to disk must be loadable and identical.
        Contract: pseudonymization mappings must survive persistence for
        GDPR Art.17 erasure operations."""
        store = LocalPiiStore(base_path=str(tmp_path))
        mappings = [
            {"uuid": "abc12345", "original": "John Doe", "label": "PERSON"},
            {"uuid": "def67890", "original": "john@example.com", "label": "EMAIL"},
        ]
        store.save_mappings("test_doc.pdf", mappings)
        loaded = store.get_mappings("test_doc.pdf")
        assert len(loaded) == 2
        assert loaded[0]["uuid"] == "abc12345"
        assert loaded[0]["original"] == "John Doe"
        assert loaded[1]["label"] == "EMAIL"

    def test_get_nonexistent_returns_empty(self, tmp_path):
        """Loading mappings for a file that was never saved returns empty list.
        Contract: no mappings is a valid state — file had no PII."""
        store = LocalPiiStore(base_path=str(tmp_path))
        loaded = store.get_mappings("nonexistent.pdf")
        assert loaded == []

    def test_get_subject_ids_returns_person_uuids_only(self, tmp_path):
        """get_subject_ids should return UUIDs for PERSON entities only.
        Contract: GDPR data subject tracking applies to natural persons,
        not email addresses or phone numbers. Only PERSON-labeled entities
        represent data subjects."""
        store = LocalPiiStore(base_path=str(tmp_path))
        mappings = [
            {"uuid": "person01", "original": "Ivan Petrov", "label": "PERSON"},
            {"uuid": "email01", "original": "ivan@example.com", "label": "EMAIL"},
            {"uuid": "person02", "original": "Maria Ivanova", "label": "PERSON"},
            {"uuid": "phone01", "original": "+359 888 123 456", "label": "PHONE"},
        ]
        store.save_mappings("mixed_doc.pdf", mappings)
        subject_ids = store.get_subject_ids("mixed_doc.pdf")
        assert set(subject_ids) == {"person01", "person02"}
        assert "email01" not in subject_ids
        assert "phone01" not in subject_ids


# =============================================================
# LocalPiiStore — GDPR Art.17 erasure methods
# =============================================================


class TestLocalPiiStoreErasure:
    """Tests for PII erasure methods (GDPR Art.17 compliance)."""

    def test_delete_by_subject_ids_removes_matching_uuids(self, tmp_path):
        """delete_by_subject_ids removes mappings matching given UUIDs across files.
        Contract (GDPR Art.17): data subjects can request deletion of their PII."""
        store = LocalPiiStore(base_path=str(tmp_path))
        store.save_mappings("doc1.pdf", [
            {"uuid": "person01", "original": "Ivan Petrov", "label": "PERSON"},
            {"uuid": "email01", "original": "ivan@example.com", "label": "EMAIL"},
        ])
        store.save_mappings("doc2.pdf", [
            {"uuid": "person01", "original": "Ivan Petrov", "label": "PERSON"},
            {"uuid": "person02", "original": "Maria Ivanova", "label": "PERSON"},
        ])

        deleted = store.delete_by_subject_ids(["person01"])

        assert deleted == 2  # One from each file
        # doc1 should still have email01
        remaining1 = store.get_mappings("doc1.pdf")
        assert len(remaining1) == 1
        assert remaining1[0]["uuid"] == "email01"
        # doc2 should still have person02
        remaining2 = store.get_mappings("doc2.pdf")
        assert len(remaining2) == 1
        assert remaining2[0]["uuid"] == "person02"

    def test_delete_by_subject_ids_removes_empty_files(self, tmp_path):
        """When all mappings are deleted from a file, the file itself is removed.
        Contract: empty PII mapping files are garbage — clean up."""
        store = LocalPiiStore(base_path=str(tmp_path))
        store.save_mappings("single.pdf", [
            {"uuid": "person01", "original": "Ivan Petrov", "label": "PERSON"},
        ])
        import os
        filepath = os.path.join(str(tmp_path), "pii_single.pdf.json")
        assert os.path.exists(filepath)

        deleted = store.delete_by_subject_ids(["person01"])

        assert deleted == 1
        assert not os.path.exists(filepath)

    def test_delete_by_subject_ids_returns_count(self, tmp_path):
        """Returns the total count of deleted mappings across all files."""
        store = LocalPiiStore(base_path=str(tmp_path))
        store.save_mappings("doc1.pdf", [
            {"uuid": "p1", "original": "A", "label": "PERSON"},
            {"uuid": "p2", "original": "B", "label": "PERSON"},
        ])
        store.save_mappings("doc2.pdf", [
            {"uuid": "p1", "original": "A", "label": "PERSON"},
        ])

        deleted = store.delete_by_subject_ids(["p1", "p2"])
        assert deleted == 3

    def test_delete_by_subject_ids_no_matches_returns_zero(self, tmp_path):
        """No matching UUIDs returns 0 without errors."""
        store = LocalPiiStore(base_path=str(tmp_path))
        store.save_mappings("doc.pdf", [
            {"uuid": "p1", "original": "A", "label": "PERSON"},
        ])
        deleted = store.delete_by_subject_ids(["nonexistent"])
        assert deleted == 0

    def test_delete_file_mappings_deletes_file(self, tmp_path):
        """delete_file_mappings removes the file and returns True."""
        store = LocalPiiStore(base_path=str(tmp_path))
        store.save_mappings("target.pdf", [
            {"uuid": "p1", "original": "A", "label": "PERSON"},
        ])
        import os
        filepath = os.path.join(str(tmp_path), "pii_target.pdf.json")
        assert os.path.exists(filepath)

        result = store.delete_file_mappings("target.pdf")

        assert result is True
        assert not os.path.exists(filepath)

    def test_delete_file_mappings_nonexistent_returns_false(self, tmp_path):
        """delete_file_mappings for a nonexistent file returns False."""
        store = LocalPiiStore(base_path=str(tmp_path))
        result = store.delete_file_mappings("nonexistent.pdf")
        assert result is False


# =============================================================
# New PII patterns -- international coverage
# =============================================================


class TestInternationalPiiPatterns:
    """Tests for new international PII patterns (Fix #7)."""

    def test_intl_phone_with_plus_prefix(self, monkeypatch):
        """International phone number with + prefix is detected."""
        monkeypatch.setattr("contract_agent.data.pii._get_model", lambda lang="en": None)
        text = "Call +44 20 7946 0958 for information."
        entities = detect_pii(text, lang="en")
        phone_ents = [e for e in entities if e["label"] == "PHONE"]
        assert any("+44" in e["text"] for e in phone_ents)

    def test_intl_phone_with_00_prefix(self, monkeypatch):
        """International phone number with 00 prefix is detected."""
        monkeypatch.setattr("contract_agent.data.pii._get_model", lambda lang="en": None)
        text = "Dial 0044 20 7946 0958 for assistance."
        entities = detect_pii(text, lang="en")
        phone_ents = [e for e in entities if e["label"] == "PHONE"]
        assert len(phone_ents) >= 1

    def test_chinese_national_id(self, monkeypatch):
        """Chinese 18-digit National ID is detected."""
        monkeypatch.setattr("contract_agent.data.pii._get_model", lambda lang="en": None)
        text = "ID number: 11010119900307001X verified."
        entities = detect_pii(text, lang="zh")
        nid_ents = [e for e in entities if e["label"] == "NATIONAL_ID"]
        assert any("11010119900307001X" in e["text"] for e in nid_ents)

    def test_uae_emirates_id(self, monkeypatch):
        """UAE Emirates ID pattern is detected."""
        monkeypatch.setattr("contract_agent.data.pii._get_model", lambda lang="en": None)
        text = "Emirates ID: 784-1985-1234567-1 on file."
        entities = detect_pii(text, lang="en")
        nid_ents = [e for e in entities if e["label"] == "NATIONAL_ID"]
        assert any("784-1985-1234567-1" in e["text"] for e in nid_ents)

    def test_uk_national_insurance_number(self, monkeypatch):
        """UK National Insurance Number is detected."""
        monkeypatch.setattr("contract_agent.data.pii._get_model", lambda lang="en": None)
        text = "NI number: AB123456C for the employee."
        entities = detect_pii(text, lang="en")
        nid_ents = [e for e in entities if e["label"] == "NATIONAL_ID"]
        assert any("AB123456C" in e["text"] for e in nid_ents)

    def test_multilingual_signature_arabic(self, monkeypatch):
        """Arabic signature marker is detected."""
        monkeypatch.setattr("contract_agent.data.pii._get_model", lambda lang="en": None)
        text = "توقيع: محمد أحمد"
        entities = detect_pii(text, lang="ar")
        sig_ents = [e for e in entities if e["label"] == "SIGNATURE"]
        assert len(sig_ents) >= 1


# =============================================================
# _load_spacy_model — EFS loader + LRU cache + fallback chain
# (DEC-063 pending). Tests monkeypatch spaCy load (EFS path is
# not available locally).
# =============================================================


class TestLoadSpacyModelEfs:
    """Unit tests for the per-language EFS loader + LRU cache."""

    @pytest.fixture(autouse=True)
    def _reset_cache(self):
        """Clear the module-level LRU before and after each test."""
        from contract_agent.data.pii import _reset_spacy_cache
        _reset_spacy_cache()
        yield
        _reset_spacy_cache()

    def _install_fake_spacy(self, monkeypatch, load_map):
        """Install a fake spacy module whose `load(path)` consults
        ``load_map`` (dict: basename of the path → loader callable
        returning a sentinel or raising OSError).

        The loader callable receives no args and returns a sentinel
        (string) that stands in for the spacy.Language object.
        """
        import sys
        import types

        fake = types.ModuleType("spacy")
        calls = {"load_count": 0, "names": []}

        def _fake_load(path):
            import os
            name = os.path.basename(str(path))
            calls["load_count"] += 1
            calls["names"].append(name)
            if name not in load_map:
                raise OSError(f"[E050] Can't find model '{name}'")
            result = load_map[name]
            if isinstance(result, Exception):
                raise result
            if callable(result):
                return result()
            return result

        fake.load = _fake_load
        monkeypatch.setitem(sys.modules, "spacy", fake)
        return calls

    def test_primary_model_loads_for_english(self, monkeypatch):
        """EN → en_core_web_sm is loaded from the EFS path."""
        from contract_agent.data.pii import _load_spacy_model

        calls = self._install_fake_spacy(monkeypatch, {
            "en_core_web_sm": "EN_NLP_SENTINEL",
        })
        nlp = _load_spacy_model("en")
        assert nlp == "EN_NLP_SENTINEL"
        assert calls["names"] == ["en_core_web_sm"]

    def test_chinese_uses_web_suffix_not_news(self, monkeypatch):
        """ZH → zh_core_web_sm (web, NOT news — DEC-063 suffix map)."""
        from contract_agent.data.pii import _load_spacy_model

        calls = self._install_fake_spacy(monkeypatch, {
            "zh_core_web_sm": "ZH_NLP",
        })
        nlp = _load_spacy_model("zh")
        assert nlp == "ZH_NLP"
        assert "zh_core_web_sm" in calls["names"]

    def test_japanese_uses_news_suffix(self, monkeypatch):
        """JA → ja_core_news_sm."""
        from contract_agent.data.pii import _load_spacy_model

        calls = self._install_fake_spacy(monkeypatch, {
            "ja_core_news_sm": "JA_NLP",
        })
        nlp = _load_spacy_model("ja")
        assert nlp == "JA_NLP"
        assert "ja_core_news_sm" in calls["names"]

    def test_fallback_to_xx_when_primary_missing(self, monkeypatch):
        """French primary missing → fallback to xx_ent_wiki_sm."""
        from contract_agent.data.pii import _load_spacy_model

        calls = self._install_fake_spacy(monkeypatch, {
            "xx_ent_wiki_sm": "XX_NLP",
        })
        nlp = _load_spacy_model("fr")
        assert nlp == "XX_NLP"
        # Primary was tried first, then xx_ent_wiki_sm.
        assert calls["names"] == ["fr_core_news_sm", "xx_ent_wiki_sm"]

    def test_bulgarian_goes_straight_to_xx(self, monkeypatch):
        """BG has no primary model → direct fallback to xx_ent_wiki_sm."""
        from contract_agent.data.pii import _load_spacy_model

        calls = self._install_fake_spacy(monkeypatch, {
            "xx_ent_wiki_sm": "XX_NLP",
        })
        nlp = _load_spacy_model("bg")
        assert nlp == "XX_NLP"
        # BG is not in _LANG_SUFFIX_MAP → primary lookup yields
        # None → we skip the primary try entirely.
        assert calls["names"] == ["xx_ent_wiki_sm"]

    def test_unknown_language_falls_back_to_xx(self, monkeypatch):
        """Unknown lang code (e.g. 'ar') → xx_ent_wiki_sm."""
        from contract_agent.data.pii import _load_spacy_model

        calls = self._install_fake_spacy(monkeypatch, {
            "xx_ent_wiki_sm": "XX_NLP",
        })
        nlp = _load_spacy_model("ar")
        assert nlp == "XX_NLP"
        assert calls["names"] == ["xx_ent_wiki_sm"]

    def test_unknown_language_routes_to_xx_fallback(
        self, tmp_path, monkeypatch,
    ):
        """Cycle 1 Stage 2 T12 — an invented language code that is NOT
        in ``_LANG_SUFFIX_MAP`` must route straight to the
        ``xx_ent_wiki_sm`` multilingual fallback WITHOUT attempting any
        per-language primary load.

        The existing ``test_unknown_language_falls_back_to_xx`` uses
        ``"ar"`` (which is a real ISO 639-1 code, just one we don't
        have a dedicated spaCy model for). This test uses a wholly
        invented ``"klingon"`` code to prove the routing is driven by
        the suffix-map absence check (``_build_model_name`` returns
        None) rather than any legitimate ISO lookup. A regression
        that started treating unknown codes as errors (KeyError) or
        fell into fail-closed on missing ``_LANG_SUFFIX_MAP`` entries
        would be caught here.

        Intent per Stage 1 brief: fallback-to-xx. This test enforces
        that design choice — unknown language does NOT raise, does
        NOT fail-closed via PiiScrubFailed, and does NOT leak as
        raw text. It loads the multilingual model instead.

        We capture the exact path(s) passed to ``spacy.load`` so a
        silent shortcut (e.g. calling spacy.load once with a non-xx
        name, or skipping the EFS root composition) would surface."""
        import os
        import sys
        import types
        from contract_agent.data import pii as pii_mod
        from contract_agent.data.pii import _load_spacy_model

        monkeypatch.setattr(pii_mod, "_EFS_MODEL_ROOT", str(tmp_path))

        captured_paths: list = []
        SENTINEL = object()

        def _fake_load(path):
            captured_paths.append(str(path))
            return SENTINEL

        fake = types.ModuleType("spacy")
        fake.load = _fake_load
        monkeypatch.setitem(sys.modules, "spacy", fake)

        nlp = _load_spacy_model("klingon")
        assert nlp is SENTINEL

        # Exactly ONE spacy.load call: primary lookup returned None so
        # the loader skipped the primary attempt and went directly to
        # the xx_ent_wiki_sm multilingual fallback.
        assert len(captured_paths) == 1, (
            f"Expected a single direct xx fallback load for unknown "
            f"lang; got {captured_paths!r}"
        )
        composed = captured_paths[0]
        expected = os.path.join(str(tmp_path), "xx_ent_wiki_sm")
        assert composed == expected, (
            f"Unknown-lang routing did not compose the xx fallback "
            f"path under EFS root: expected {expected!r}, got "
            f"{composed!r}"
        )
        assert composed.endswith("xx_ent_wiki_sm"), (
            f"Composed path does not end in xx fallback model name: "
            f"{composed!r}"
        )

    def test_both_missing_raises_pii_scrub_failed(self, monkeypatch):
        """Primary AND fallback both missing → PiiScrubFailed (DEC-020)."""
        from contract_agent.data.pii import _load_spacy_model, PiiScrubFailed

        self._install_fake_spacy(monkeypatch, {})  # nothing loads
        with pytest.raises(PiiScrubFailed) as exc_info:
            _load_spacy_model("fr")
        assert "fr" in str(exc_info.value)

    def test_lru_cache_hit_avoids_second_load(self, monkeypatch):
        """Second call for same lang hits cache — no new spacy.load."""
        from contract_agent.data.pii import _load_spacy_model

        calls = self._install_fake_spacy(monkeypatch, {
            "en_core_web_sm": "EN_NLP",
        })
        _load_spacy_model("en")
        _load_spacy_model("en")
        _load_spacy_model("en")
        assert calls["load_count"] == 1

    def test_lru_eviction_at_capacity_plus_one(self, monkeypatch):
        """Loading 6 distinct langs evicts the oldest from the LRU."""
        from contract_agent.data.pii import (
            _load_spacy_model,
            _MODEL_CACHE,
            _LRU_CAPACITY,
        )

        assert _LRU_CAPACITY == 5

        load_map = {
            "en_core_web_sm": "EN",
            "fr_core_news_sm": "FR",
            "es_core_news_sm": "ES",
            "it_core_news_sm": "IT",
            "pt_core_news_sm": "PT",
            "de_core_news_sm": "DE",  # DE not in _LANG_SUFFIX_MAP;
                                       # use a known one instead
            "nl_core_news_sm": "NL",
            "xx_ent_wiki_sm": "XX",
        }
        self._install_fake_spacy(monkeypatch, load_map)

        for lang in ["en", "fr", "es", "it", "pt"]:
            _load_spacy_model(lang)
        # Cache now holds 5 entries
        assert set(_MODEL_CACHE.keys()) == {"en", "fr", "es", "it", "pt"}

        # 6th distinct language load — the oldest ("en") is evicted,
        # and the remaining entries preserve FIFO insertion order with
        # "nl" at the MRU tail. Asserting the full ordered key list
        # (not just "en not in cache") catches regressions where
        # eviction or recency-refresh logic silently diverges from
        # OrderedDict semantics.
        _load_spacy_model("nl")
        assert list(_MODEL_CACHE.keys()) == ["fr", "es", "it", "pt", "nl"]
        assert "en" not in _MODEL_CACHE

    def test_lru_eviction_respects_recency_refresh(self, monkeypatch):
        """Cycle 1 T02 — LRU is access-order, not insert-order (FIFO).

        Strengthens the recency-refresh contract: after filling the
        cache with [en, fr, es, it, pt], TOUCH "en" (re-access) to
        promote it to MRU. The 6th distinct load ("nl") must then
        evict "fr" — the oldest by access order — NOT "en" (the
        oldest by insert order). A FIFO-by-insertion implementation
        would evict "en" and pass the simpler "plus-one" eviction
        test; this one catches that regression."""
        from contract_agent.data.pii import _load_spacy_model, _MODEL_CACHE

        load_map = {
            "en_core_web_sm": "EN",
            "fr_core_news_sm": "FR",
            "es_core_news_sm": "ES",
            "it_core_news_sm": "IT",
            "pt_core_news_sm": "PT",
            "nl_core_news_sm": "NL",
        }
        self._install_fake_spacy(monkeypatch, load_map)

        for lang in ["en", "fr", "es", "it", "pt"]:
            _load_spacy_model(lang)
        # Re-access "en" — must be a cache HIT that moves it to MRU.
        _load_spacy_model("en")
        # After the refresh, insert order was {fr, es, it, pt, en}
        # with "fr" now the LRU (oldest by access).
        _load_spacy_model("nl")
        # Full ordering asserted: "fr" evicted, "en" survives, "nl"
        # is the newest at the tail.
        assert list(_MODEL_CACHE.keys()) == ["es", "it", "pt", "en", "nl"]
        assert "fr" not in _MODEL_CACHE
        assert "en" in _MODEL_CACHE

    def test_lru_hit_refreshes_recency(self, monkeypatch):
        """Hitting an entry moves it to MRU so it survives eviction."""
        from contract_agent.data.pii import _load_spacy_model, _MODEL_CACHE

        load_map = {
            "en_core_web_sm": "EN",
            "fr_core_news_sm": "FR",
            "es_core_news_sm": "ES",
            "it_core_news_sm": "IT",
            "pt_core_news_sm": "PT",
            "nl_core_news_sm": "NL",
        }
        self._install_fake_spacy(monkeypatch, load_map)

        for lang in ["en", "fr", "es", "it", "pt"]:
            _load_spacy_model(lang)
        # Touch "en" to make it MRU
        _load_spacy_model("en")
        # Now load "nl" — the LRU should be "fr" (oldest untouched)
        _load_spacy_model("nl")
        assert "en" in _MODEL_CACHE  # survived because it was touched
        assert "fr" not in _MODEL_CACHE  # evicted

    def test_lru_holds_exactly_five_at_capacity(self, monkeypatch):
        """Cycle 1 Stage 3 M03 — loading EXACTLY _LRU_CAPACITY distinct
        languages must NOT evict any entries.

        Why this test exists: ``pii._load_spacy_model`` guards the
        eviction loop with ``while len(_MODEL_CACHE) > _LRU_CAPACITY``.
        The mutation-testing pass flagged that flipping ``>`` to ``>=``
        would not be caught by ``test_lru_eviction_at_capacity_plus_one``
        alone — that test loads 6 models and checks the final 5-entry
        state, which matches regardless of whether eviction fired at
        5 or 6. A ``>=`` mutant would evict the oldest at load #5 and
        still end up with {fr, es, it, pt, nl} (one earlier than
        intended), which is indistinguishable from the correct
        behavior when you only look at the end state.

        The strong signal here: AFTER loading exactly 5 distinct langs
        and BEFORE loading a 6th, all 5 must coexist. If the bound is
        ``>=``, one of the 5 would already have been evicted and the
        count / membership assertion would fail.

        Paired with ``test_lru_eviction_at_capacity_plus_one`` this
        covers both ends of the boundary: exactly-at-capacity (no
        eviction) and past-capacity (evict oldest). Together they
        pin the eviction threshold to exactly ``> _LRU_CAPACITY``."""
        from contract_agent.data.pii import (
            _load_spacy_model,
            _MODEL_CACHE,
            _LRU_CAPACITY,
            _build_model_name,
        )

        assert _LRU_CAPACITY == 5, (
            "This test is wired to _LRU_CAPACITY=5; adjust if that "
            "binding ever changes."
        )

        # Five distinct languages, each with a dedicated primary
        # model in _LANG_SUFFIX_MAP (so _build_model_name returns
        # a real name and the loader takes the primary branch,
        # which is the branch the bound-check guards).
        langs = ["en", "fr", "es", "it", "pt"]
        load_map = {
            "en_core_web_sm": "EN_NLP",
            "fr_core_news_sm": "FR_NLP",
            "es_core_news_sm": "ES_NLP",
            "it_core_news_sm": "IT_NLP",
            "pt_core_news_sm": "PT_NLP",
        }
        self._install_fake_spacy(monkeypatch, load_map)

        for lang in langs:
            _load_spacy_model(lang)

        # Boundary invariant: cache holds exactly _LRU_CAPACITY
        # entries, no evictions have fired yet. A ``>=`` mutant
        # would have evicted one, dropping this count to 4.
        assert len(_MODEL_CACHE) == _LRU_CAPACITY, (
            f"Cache size drift at exactly-at-capacity boundary: "
            f"expected {_LRU_CAPACITY}, got {len(_MODEL_CACHE)}. "
            f"A ``>=`` off-by-one mutant would fail here by "
            f"triggering premature eviction."
        )

        # Explicit per-entry presence check: iterate through the
        # cache keys and assert each expected lang resolved into
        # the cache via its model-name route. This catches a
        # mutant that evicts a specific entry (not just the size
        # mismatch) — e.g., a mutation that changed the recency
        # refresh order.
        for lang in langs:
            assert lang in _MODEL_CACHE, (
                f"Language {lang!r} unexpectedly absent from cache "
                f"at the exactly-at-capacity boundary; cache keys "
                f"observed: {list(_MODEL_CACHE.keys())!r}. If the "
                f"eviction bound regressed to ``>=`` this is where "
                f"the first symptom surfaces."
            )
            # And the build_model_name → cache-routing contract:
            # the cache key is the bare lang code, and each lang
            # here has a primary model name.
            primary_name = _build_model_name(lang)
            assert primary_name is not None, (
                f"Test pre-condition broken: {lang!r} no longer has "
                f"a primary model in _LANG_SUFFIX_MAP"
            )

    def test_path_traversal_lang_code_falls_back_to_xx(
        self, tmp_path, monkeypatch,
    ):
        """Cycle 1 Stage 3 M04 — adversarial lang codes containing
        path-traversal or absolute-path characters must NOT escape
        the ``_EFS_MODEL_ROOT`` sandbox.

        Why this test exists: ``_build_model_name`` looks up the lang
        in ``_LANG_SUFFIX_MAP`` and returns ``None`` for any code not
        in the map. Any path-like lang code (``"../etc"``,
        ``"/absolute/path"``, ``"..\\windows"``) therefore yields
        ``None`` → the loader skips the primary branch entirely and
        routes straight to ``xx_ent_wiki_sm`` under the EFS root. The
        attacker-controlled string is NEVER substituted into a path
        composition.

        This test is a defense-in-depth check for a future refactor
        that might accidentally bypass the suffix-map lookup (e.g.
        using ``lang`` directly in path composition, or concatenating
        a raw lang code into a model-name template without first
        validating via ``_build_model_name``). If such a regression
        ever lands, this test will fail because the captured
        spacy.load path would contain ``..`` or an absolute-path
        prefix.

        Assertions:
          1. The loader does NOT raise on adversarial input.
          2. Exactly ONE spacy.load call (direct xx fallback, no
             attempted primary on the malicious string).
          3. The composed path starts with the patched EFS root
             (no absolute-path escape).
          4. The composed path contains no ``..`` segment (no
             relative-path escape).
          5. The composed path ends in the ``xx_ent_wiki_sm`` model
             name (correct fallback routing).
        """
        import os
        import sys
        import types
        from contract_agent.data import pii as pii_mod
        from contract_agent.data.pii import (
            _load_spacy_model,
            _build_model_name,
        )

        monkeypatch.setattr(pii_mod, "_EFS_MODEL_ROOT", str(tmp_path))

        # Adversarial lang codes that would be dangerous if the
        # loader ever placed the raw lang string into a path:
        #   "../etc"          — parent-dir traversal
        #   "/absolute/path"  — absolute-path escape
        adversarial_langs = ["../etc", "/absolute/path"]

        for bad_lang in adversarial_langs:
            # Pre-condition — the suffix-map lookup must refuse to
            # compose a primary model name for a path-like lang.
            # This is the first-line contract that M04 protects.
            assert _build_model_name(bad_lang) is None, (
                f"_build_model_name({bad_lang!r}) unexpectedly "
                f"returned a model name. This is the critical "
                f"fail-closed contract for M04: path-like lang "
                f"codes MUST NOT yield a primary name that would "
                f"feed into os.path.join(_EFS_MODEL_ROOT, ...). "
                f"If this invariant is broken the attack surface "
                f"becomes real, not hypothetical."
            )

            # Reset the cache so each adversarial case is isolated
            # (a prior bad_lang's load would otherwise be cached).
            pii_mod._reset_spacy_cache()

            captured_paths: list = []
            SENTINEL = object()

            def _fake_load(path):
                # Record the EXACT path string passed to spacy.load
                # — no normalization, no os.path tricks. If the
                # loader ever passes an attacker-controlled string,
                # it will show up here verbatim.
                captured_paths.append(str(path))
                return SENTINEL

            fake = types.ModuleType("spacy")
            fake.load = _fake_load
            monkeypatch.setitem(sys.modules, "spacy", fake)

            nlp = _load_spacy_model(bad_lang)
            # Contract 1: no crash.
            assert nlp is SENTINEL, (
                f"Loader returned unexpected object for adversarial "
                f"lang={bad_lang!r}: {nlp!r}"
            )

            # Contract 2: exactly one spacy.load call (direct xx
            # fallback, no primary attempt). If the loader had tried
            # a primary first with the malicious string, we'd see
            # TWO calls here — one attempted-primary, one xx.
            assert len(captured_paths) == 1, (
                f"Adversarial lang={bad_lang!r} triggered "
                f"{len(captured_paths)} spacy.load calls; expected "
                f"exactly 1 (direct xx fallback). Observed paths: "
                f"{captured_paths!r}. A >1 count means the loader "
                f"attempted to compose a primary path with the "
                f"malicious string — that's a regression."
            )
            composed = captured_paths[0]

            # Contract 3: path is rooted under the patched EFS root.
            # An absolute-path lang code ("/absolute/path") would
            # otherwise let ``os.path.join`` discard the EFS root
            # prefix (POSIX os.path.join semantics: a later absolute
            # component replaces earlier components).
            assert composed.startswith(str(tmp_path)), (
                f"Composed path for adversarial lang={bad_lang!r} "
                f"escaped the EFS root sandbox: "
                f"{composed!r} does NOT start with "
                f"{str(tmp_path)!r}. This is the M04 critical "
                f"boundary — any regression that lets attacker "
                f"input into the path would surface here."
            )

            # Contract 4: no ``..`` component survives. ``..`` in
            # the lang code would let a relative-path escape past
            # the root (../../etc/passwd style attack). If the
            # suffix-map filter ever loses its ``None`` return for
            # path-like codes, this assertion catches the leak.
            assert ".." not in composed, (
                f"Composed path contains '..' traversal segment "
                f"for adversarial lang={bad_lang!r}: {composed!r}. "
                f"Suffix-map lookup regression — raw lang string "
                f"is reaching path composition."
            )

            # Contract 5: the fallback routing landed on xx, not
            # on the malicious string.
            expected = os.path.join(str(tmp_path), "xx_ent_wiki_sm")
            assert composed == expected, (
                f"Adversarial lang={bad_lang!r} did not route to "
                f"xx_ent_wiki_sm fallback under EFS root: "
                f"expected {expected!r}, got {composed!r}"
            )
            assert composed.endswith("xx_ent_wiki_sm"), (
                f"Adversarial lang={bad_lang!r} composed path "
                f"does not end in xx fallback model name: "
                f"{composed!r}"
            )

    def test_thread_safety_single_underlying_load(self, monkeypatch):
        """Cycle 1 T01 — strengthened.

        Under a ``threading.Barrier(N)`` all N threads miss the cache
        simultaneously. The per-language loading lock serializes the
        slow path: the first thread performs the spacy.load() call,
        publishes to the cache, and releases the lock; all other
        threads, on acquiring the lock, re-check the cache and find
        the published entry — they do NOT call spacy.load() again.

        Strong assertion (upgrades from the prior "each thread got a
        sentinel + cache has 1 entry" form): the underlying loader is
        called exactly ONCE even when all callers race the miss. The
        docstring for ``_load_spacy_model`` promises "exactly one
        load in the common case"; this test verifies that promise
        under the worst-case race condition."""
        import threading
        from contract_agent.data.pii import _load_spacy_model, _MODEL_CACHE

        # Use a shared sentinel so every load returns the same object.
        SENTINEL = object()
        calls = self._install_fake_spacy(monkeypatch, {
            "en_core_web_sm": SENTINEL,
        })

        N = 8
        barrier = threading.Barrier(N)
        results: list = []
        results_lock = threading.Lock()

        def worker():
            # All threads arrive at the barrier and release
            # simultaneously, maximising the probability that N > 1
            # of them observe the initial cache miss on entry.
            barrier.wait(timeout=5.0)
            nlp = _load_spacy_model("en")
            with results_lock:
                results.append(nlp)

        threads = [threading.Thread(target=worker) for _ in range(N)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(results) == N
        assert all(r is SENTINEL for r in results)
        assert list(_MODEL_CACHE.keys()) == ["en"]
        # Strong property: the per-language loading lock guarantees
        # exactly ONE underlying spacy.load() call even under a
        # Barrier-forced race. If someone ever relaxes that lock
        # (or regresses the double-checked publish), this count
        # will jump to N and this test will catch it.
        assert calls["load_count"] == 1, (
            f"Expected exactly 1 spacy.load() call under Barrier race, "
            f"got {calls['load_count']}. Per-language loading lock "
            f"contract violated."
        )

    def test_get_model_graceful_on_pii_scrub_failed(self, monkeypatch):
        """_get_model returns None (fail-open) when the EFS chain is
        exhausted — so ingest._process_pii can continue with regex
        only. External-search's _scrub_pii calls _load_spacy_model
        directly to get the fail-closed raise."""
        from contract_agent.data.pii import _get_model

        self._install_fake_spacy(monkeypatch, {})
        assert _get_model("fr") is None

    def test_load_model_with_nested_versioned_subdir(
        self, tmp_path, monkeypatch
    ):
        """Cycle 1 F01 — _load_from_efs must tolerate pip's nested
        versioned model layout.

        pip install spacy-model-wheel unpacks as
        ``<root>/<model>/<model-version>/meta.json``. The infra
        engineer's ``upload.sh`` is expected to flatten this, but
        if that step ever drifts (a pip upgrade changes install
        tree), the loader must fall back to globbing one level
        deep for ``*/meta.json`` before raising OSError. This test
        builds that nested layout in ``tmp_path`` and verifies
        spaCy is invoked with the deeper directory."""
        import os
        import sys
        import types
        from contract_agent.data import pii as pii_mod

        # Build fake EFS layout:
        #   <tmp>/en_core_web_sm/en_core_web_sm-3.7.1/meta.json
        #   <tmp>/en_core_web_sm/en_core_web_sm-3.7.1/config.cfg
        outer = tmp_path / "en_core_web_sm"
        inner = outer / "en_core_web_sm-3.7.1"
        inner.mkdir(parents=True)
        (inner / "meta.json").write_text('{"name": "en_core_web_sm"}')
        (inner / "config.cfg").write_text("# minimal spaCy config")

        # Point the loader at our fake root.
        monkeypatch.setattr(pii_mod, "_EFS_MODEL_ROOT", str(tmp_path))

        # Fake spacy where load(flat) raises E053 but load(nested) works.
        load_paths: list = []
        SENTINEL = object()

        def _fake_load(path):
            path_str = str(path)
            load_paths.append(path_str)
            # Flat path has no meta.json — simulate spaCy's OSError
            if path_str == str(outer):
                raise OSError(
                    "[E053] Could not read meta.json from %s" % path_str
                )
            return SENTINEL

        fake = types.ModuleType("spacy")
        fake.load = _fake_load
        monkeypatch.setitem(sys.modules, "spacy", fake)

        # Call the low-level loader directly.
        result = pii_mod._load_from_efs("en_core_web_sm")

        assert result is SENTINEL
        # Flat path tried first (errors), then nested path used.
        assert len(load_paths) == 2
        assert load_paths[0] == str(outer)
        assert load_paths[1] == str(inner)

    def test_load_model_both_flat_and_nested_missing_reraises(
        self, tmp_path, monkeypatch
    ):
        """Cycle 1 F01 — fail-closed boundary preserved.

        If neither the flat path NOR the nested glob yields a valid
        model, ``_load_from_efs`` must re-raise the original OSError
        so that ``_load_spacy_model`` converts it into PiiScrubFailed
        (fail-closed per DEC-020). The defensive fallback must NEVER
        silently succeed on a broken layout."""
        import os
        import sys
        import types
        from contract_agent.data import pii as pii_mod

        # Fake EFS where the model directory exists but has NO content
        outer = tmp_path / "en_core_web_sm"
        outer.mkdir(parents=True)
        monkeypatch.setattr(pii_mod, "_EFS_MODEL_ROOT", str(tmp_path))

        def _fake_load(path):
            raise OSError("[E053] Could not read meta.json from %s" % path)

        fake = types.ModuleType("spacy")
        fake.load = _fake_load
        monkeypatch.setitem(sys.modules, "spacy", fake)

        # No nested meta.json exists, so glob returns empty → re-raise.
        with pytest.raises(OSError):
            pii_mod._load_from_efs("en_core_web_sm")

    def test_load_from_efs_flat_path_composition_is_under_efs_root(
        self, tmp_path, monkeypatch
    ):
        """Cycle 1 T05 — _load_from_efs must compose the flat path as
        ``<_EFS_MODEL_ROOT>/<model_name>``.

        The earlier tests fake spacy.load via basename inspection,
        which would tolerate an off-by-one in ``os.path.join`` (e.g.
        concatenating without separator, or accidentally doubling
        the root). Here we capture the FULL path string as passed
        to ``spacy.load`` and assert it:
          1. starts with the patched EFS root (no stray prefix), and
          2. ends with the exact model name (no double-join, no
             trailing separator drift).
        """
        import os
        import sys
        import types
        from contract_agent.data import pii as pii_mod

        # Point loader at a bespoke root so we can assert composition.
        monkeypatch.setattr(pii_mod, "_EFS_MODEL_ROOT", str(tmp_path))

        captured_paths: list = []
        SENTINEL = object()

        def _fake_load(path):
            # Record path EXACTLY as received — no normalization.
            captured_paths.append(str(path))
            return SENTINEL

        fake = types.ModuleType("spacy")
        fake.load = _fake_load
        monkeypatch.setitem(sys.modules, "spacy", fake)

        result = pii_mod._load_from_efs("en_core_web_sm")
        assert result is SENTINEL

        # Full path composition assertion: <root>/en_core_web_sm.
        assert len(captured_paths) == 1
        composed = captured_paths[0]
        expected = os.path.join(str(tmp_path), "en_core_web_sm")
        assert composed == expected, (
            f"Flat path composition drift: expected {expected!r}, "
            f"got {composed!r}"
        )
        assert composed.startswith(str(tmp_path)), (
            f"Composed path does not start with EFS root "
            f"({str(tmp_path)!r}): {composed!r}"
        )
        assert composed.endswith("en_core_web_sm"), (
            f"Composed path does not end with model name: "
            f"{composed!r}"
        )

    def test_load_spacy_model_fr_fallback_path_composition(
        self, tmp_path, monkeypatch
    ):
        """Cycle 1 T05 — fallback chain path composition for a
        non-EN language.

        When the FR primary ``fr_core_news_sm`` is missing on EFS
        and the loader falls through to ``xx_ent_wiki_sm``, BOTH
        spacy.load calls must compose their paths under the
        same EFS root with the exact model-name suffix. An
        off-by-one in the join would fail here; the earlier
        basename-only fake would not catch it."""
        import os
        import sys
        import types
        from contract_agent.data import pii as pii_mod
        from contract_agent.data.pii import _load_spacy_model

        monkeypatch.setattr(pii_mod, "_EFS_MODEL_ROOT", str(tmp_path))

        captured_paths: list = []
        SENTINEL = object()

        def _fake_load(path):
            path_str = str(path)
            captured_paths.append(path_str)
            # Primary FR path fails; xx fallback succeeds.
            if path_str.endswith("fr_core_news_sm"):
                raise OSError("[E050] Can't find model 'fr_core_news_sm'")
            return SENTINEL

        fake = types.ModuleType("spacy")
        fake.load = _fake_load
        monkeypatch.setitem(sys.modules, "spacy", fake)

        # No nested versioned subdirs exist — flat path is the only
        # option and the primary will surface OSError to trigger the
        # xx fallback in _load_spacy_model.
        nlp = _load_spacy_model("fr")
        assert nlp is SENTINEL

        # Two spacy.load calls: FR primary (failed), then xx fallback.
        assert len(captured_paths) == 2
        fr_path, xx_path = captured_paths
        expected_fr = os.path.join(str(tmp_path), "fr_core_news_sm")
        expected_xx = os.path.join(str(tmp_path), "xx_ent_wiki_sm")
        assert fr_path == expected_fr, (
            f"FR primary path composition drift: {fr_path!r} != "
            f"{expected_fr!r}"
        )
        assert xx_path == expected_xx, (
            f"xx fallback path composition drift: {xx_path!r} != "
            f"{expected_xx!r}"
        )
        # Belt-and-braces: both start with the root and end with
        # their model suffix.
        assert fr_path.startswith(str(tmp_path))
        assert xx_path.startswith(str(tmp_path))
        assert fr_path.endswith("fr_core_news_sm")
        assert xx_path.endswith("xx_ent_wiki_sm")


# =============================================================
# Cycle 1 Stage 2 T10 — caplog coverage for the
# `spacy_model_load` timing observability line. A future refactor
# that drops the log or renames the keys would silently break
# the CloudWatch metric filter; these tests lock the log format.
# =============================================================


class TestSpacyModelLoadLogging:
    """Structured-log coverage for ``_load_from_efs`` timing events.

    ``contract_agent.data.pii._load_from_efs`` emits an INFO-level
    ``spacy_model_load`` event after every successful spacy.load,
    containing three keys that an operator-facing CloudWatch metric
    filter reads:

      * ``model_name`` — which model was actually loaded
      * ``duration_ms`` — wall-clock load time (non-negative int)
      * ``path_variant`` — ``flat`` or ``nested`` layout served it

    These tests assert the log is emitted on BOTH the flat-success
    and nested-fallback paths, with the correct ``path_variant``
    marker on each branch and a non-negative integer duration. A
    regression that reshapes the keys, drops the log, or changes
    the level would be caught here."""

    def _install_fake_spacy(self, monkeypatch, loader):
        """Minimal fake spacy module whose ``load`` is ``loader``."""
        import sys
        import types

        fake = types.ModuleType("spacy")
        fake.load = loader
        monkeypatch.setitem(sys.modules, "spacy", fake)

    def _assert_timing_log(
        self, rec, *, expected_model_name: str,
        expected_path_variant: str,
    ) -> None:
        """Validate a single LogRecord emitted by _load_from_efs.

        Asserts:
          - level is INFO
          - formatted message starts with ``spacy_model_load``
          - message embeds ``model_name=<expected>``,
            ``path_variant=<expected>``, and a non-negative-integer
            ``duration_ms=<N>``

        The log uses positional ``%s/%d`` format args (not a
        structured-log ``extra``), so we inspect the formatted
        message text — which is exactly what the CloudWatch
        metric filter will see in the live log stream.
        """
        import logging
        import re

        assert rec.levelno == logging.INFO, (
            f"spacy_model_load event must be INFO-level (operator "
            f"metric filter relies on this); got {rec.levelname!r}"
        )
        msg = rec.getMessage()
        assert msg.startswith("spacy_model_load"), (
            f"Log line must begin with the literal event tag "
            f"'spacy_model_load' so the CloudWatch metric filter "
            f"can pin on it; got {msg!r}"
        )
        assert f"model_name={expected_model_name}" in msg, (
            f"model_name field missing or renamed in {msg!r}"
        )
        assert f"path_variant={expected_path_variant}" in msg, (
            f"path_variant field missing or wrong value in {msg!r} "
            f"(expected {expected_path_variant!r})"
        )
        m = re.search(r"duration_ms=(\d+)", msg)
        assert m is not None, (
            f"duration_ms=<int> field missing from {msg!r}"
        )
        duration_ms = int(m.group(1))
        assert duration_ms >= 0, (
            f"duration_ms must be non-negative; got {duration_ms} "
            f"in {msg!r}"
        )

    def test_flat_success_emits_spacy_model_load_log(
        self, tmp_path, monkeypatch, caplog,
    ):
        """A successful flat-layout load emits one INFO event with
        ``path_variant=flat`` and the exact model name."""
        import logging
        from contract_agent.data import pii as pii_mod

        # Point the loader at a scratch root; the fake spacy.load
        # does not touch the filesystem so the directory can be
        # empty.
        monkeypatch.setattr(pii_mod, "_EFS_MODEL_ROOT", str(tmp_path))

        SENTINEL = object()

        def _fake_load(path):
            return SENTINEL

        self._install_fake_spacy(monkeypatch, _fake_load)

        caplog.set_level(logging.INFO, logger="contract_agent.data.pii")
        result = pii_mod._load_from_efs("en_core_web_sm")
        assert result is SENTINEL

        # Filter to only the structured timing event (the nested-
        # fallback branch also emits a different INFO line when it
        # triggers; here it should NOT trigger).
        timing_records = [
            r for r in caplog.records
            if r.getMessage().startswith("spacy_model_load")
        ]
        assert len(timing_records) == 1, (
            f"Expected exactly one 'spacy_model_load' event on the "
            f"flat-success path; got {len(timing_records)}: "
            f"{[r.getMessage() for r in timing_records]!r}"
        )
        self._assert_timing_log(
            timing_records[0],
            expected_model_name="en_core_web_sm",
            expected_path_variant="flat",
        )

    def test_nested_fallback_emits_spacy_model_load_log_with_nested(
        self, tmp_path, monkeypatch, caplog,
    ):
        """When the flat path fails and the nested versioned subdir
        rescues the load, the timing event must fire with
        ``path_variant=nested``. (An additional non-structured INFO
        line — 'not found at flat path ... using nested versioned
        subdir' — is expected and tolerated; we filter on the
        structured ``spacy_model_load`` prefix.)"""
        import logging
        from contract_agent.data import pii as pii_mod

        # Build a nested versioned layout:
        #   <tmp>/fr_core_news_sm/fr_core_news_sm-3.7.1/meta.json
        outer = tmp_path / "fr_core_news_sm"
        inner = outer / "fr_core_news_sm-3.7.1"
        inner.mkdir(parents=True)
        (inner / "meta.json").write_text('{"name": "fr_core_news_sm"}')

        monkeypatch.setattr(pii_mod, "_EFS_MODEL_ROOT", str(tmp_path))

        SENTINEL = object()

        def _fake_load(path):
            # Flat path raises; nested path succeeds. This mirrors
            # spaCy's real behavior on a non-flattened layout.
            if str(path) == str(outer):
                raise OSError(
                    "[E053] Could not read meta.json from %s" % path
                )
            return SENTINEL

        self._install_fake_spacy(monkeypatch, _fake_load)

        caplog.set_level(logging.INFO, logger="contract_agent.data.pii")
        result = pii_mod._load_from_efs("fr_core_news_sm")
        assert result is SENTINEL

        timing_records = [
            r for r in caplog.records
            if r.getMessage().startswith("spacy_model_load")
        ]
        assert len(timing_records) == 1, (
            f"Expected exactly one 'spacy_model_load' event on the "
            f"nested-fallback path; got {len(timing_records)}: "
            f"{[r.getMessage() for r in timing_records]!r}"
        )
        self._assert_timing_log(
            timing_records[0],
            expected_model_name="fr_core_news_sm",
            expected_path_variant="nested",
        )
