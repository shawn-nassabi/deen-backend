"""
DEE-69 batch MT script tests.

Deterministic unit tests (mocked, no network/DB) for scripts/translate_lessons.py:
CLI parsing, entity-type resolution, translate_text() claude-CLI subprocess mock
(including the hardened Qur'an-preservation system prompt), upsert_translation()'s
idempotent merge/commit shape, dry-run safety (never calls the claude CLI or writes to
the DB), --limit sampling, and source_hash-based staleness skip/re-translate.
Also covers core.utils.source_text_hash.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from core.utils import source_text_hash
from db.models.lesson_content import LessonContent
from db.models.lessons import Lesson
from scripts.translate_lessons import (
    CLAUDE_TIMEOUT_SECONDS,
    DEFAULT_MODEL,
    ENTITY_FIELD_MAP,
    ENTITY_TYPE_CHOICES,
    MAX_TRANSLATION_ATTEMPTS,
    SUPPORTED_LANGUAGES,
    _resolve_enabled_entity_types,
    parse_args,
    run_batch,
    translate_text,
    upsert_translation,
)


# ================================================================
# core.utils.source_text_hash
# ================================================================


class TestSourceTextHash:
    def test_deterministic_for_same_input(self):
        assert source_text_hash("some text") == source_text_hash("some text")

    def test_different_input_yields_different_hash(self):
        assert source_text_hash("some text") != source_text_hash("other text")

    def test_empty_and_none_hash_the_same_deterministic_value(self):
        assert source_text_hash("") == source_text_hash(None)
        assert source_text_hash(None) != ""


# ================================================================
# parse_args
# ================================================================


class TestParseArgs:
    def test_defaults(self):
        args = parse_args([])
        assert args.languages == ",".join(SUPPORTED_LANGUAGES)
        assert args.entity_type == "all"
        assert args.dry_run is False
        assert args.model == DEFAULT_MODEL
        assert args.limit is None


# ================================================================
# _resolve_enabled_entity_types
# ================================================================


class TestResolveEnabledEntityTypes:
    def test_all_returns_every_entity_type_in_table_order(self):
        assert _resolve_enabled_entity_types("all") == [
            "lesson",
            "lesson_content",
            "quiz_question",
            "quiz_choice",
            "hikmah_tree",
        ]
        assert _resolve_enabled_entity_types("all") == ENTITY_TYPE_CHOICES

    def test_single_entity_type_passthrough(self):
        assert _resolve_enabled_entity_types("hikmah_tree") == ["hikmah_tree"]


# ================================================================
# translate_text
# ================================================================


class TestTranslateText:
    def test_calls_subprocess_with_expected_command_and_returns_stripped_output(self):
        fake_result = SimpleNamespace(returncode=0, stdout="  translated output  ", stderr="")
        with patch("scripts.translate_lessons.subprocess.run", return_value=fake_result) as mocked_run:
            result = translate_text(model="sonnet", text="source text", language="urdu")

        assert result == "translated output"
        mocked_run.assert_called_once()
        args, kwargs = mocked_run.call_args
        command = args[0]
        for expected in ["claude", "-p", "--model", "sonnet", "--system-prompt", "--safe-mode", "--tools", "", "--no-session-persistence"]:
            assert expected in command

        system_prompt_index = command.index("--system-prompt") + 1
        system_prompt = command[system_prompt_index]
        assert "urdu" in system_prompt
        assert "Qur'an" in system_prompt or "Qur’an" in system_prompt
        assert "verbatim" in system_prompt.lower() or "EXACTLY" in system_prompt

        # source is delimited so lesson/quiz content is never mistaken for an instruction
        assert kwargs["input"] == "<<<BEGIN_SOURCE>>>\nsource text\n<<<END_SOURCE>>>"
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True
        assert kwargs["timeout"] == CLAUDE_TIMEOUT_SECONDS

    def test_raises_on_nonzero_returncode(self):
        fake_result = SimpleNamespace(returncode=1, stdout="", stderr="boom")
        with patch("scripts.translate_lessons.subprocess.run", return_value=fake_result):
            try:
                translate_text(model="sonnet", text="text", language="urdu")
                assert False, "expected RuntimeError"
            except RuntimeError as exc:
                assert "claude CLI exited" in str(exc)

    def test_raises_on_empty_output(self):
        fake_result = SimpleNamespace(returncode=0, stdout="   ", stderr="")
        with patch("scripts.translate_lessons.subprocess.run", return_value=fake_result):
            try:
                translate_text(model="sonnet", text="text", language="urdu")
                assert False, "expected RuntimeError"
            except RuntimeError as exc:
                assert "empty output" in str(exc)

    def test_retries_on_refusal_then_returns_translation(self):
        # First invocation returns a refusal/meta-response; retry returns a real translation.
        results = [
            SimpleNamespace(returncode=0, stdout="Maaf, saya tidak dapat memproses permintaan ini.", stderr=""),
            SimpleNamespace(returncode=0, stdout="  terjemahan sebenar  ", stderr=""),
        ]
        with patch("scripts.translate_lessons.subprocess.run", side_effect=results) as mocked_run:
            out = translate_text(model="sonnet", text="text", language="bahasa melayu")
        assert out == "terjemahan sebenar"
        assert mocked_run.call_count == 2

    def test_raises_when_refusal_persists(self):
        refusal = SimpleNamespace(
            returncode=0, stdout="I apologize, but the text was not provided to me.", stderr=""
        )
        with patch("scripts.translate_lessons.subprocess.run", return_value=refusal) as mocked_run:
            try:
                translate_text(model="sonnet", text="text", language="german")
                assert False, "expected RuntimeError"
            except RuntimeError as exc:
                assert "kept returning an invalid translation" in str(exc)
                assert "refusal" in str(exc)
        assert mocked_run.call_count == MAX_TRANSLATION_ATTEMPTS


# ================================================================
# upsert_translation
# ================================================================


class _FakeUpsertSession:
    def __init__(self, recorder: dict):
        self._recorder = recorder

    def merge(self, row):
        self._recorder["merged_row"] = row

    def commit(self):
        self._recorder["committed"] = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestUpsertTranslation:
    def test_constructs_row_and_merges_commits(self):
        recorder: dict = {}

        def session_factory():
            return _FakeUpsertSession(recorder)

        upsert_translation(
            session_factory,
            entity_type="lesson_content",
            entity_id=5,
            field="content_body",
            language="urdu",
            translated_text="translated body",
            model_name="sonnet",
            source_hash="abc123",
        )

        assert recorder.get("committed") is True
        row = recorder["merged_row"]
        assert row.entity_type == "lesson_content"
        assert row.entity_id == 5
        assert row.field == "content_body"
        assert row.language == "urdu"
        assert row.translated_text == "translated body"
        assert row.source == "mt"
        assert row.model == "sonnet"
        assert row.source_hash == "abc123"
        assert row.translated_at.tzinfo is not None
        assert row.translated_at <= datetime.now(timezone.utc)


# ================================================================
# run_batch
# ================================================================


class _FakeSourceRow:
    def __init__(self, id, **fields):
        self.id = id
        for key, value in fields.items():
            setattr(self, key, value)


class _FakeSourceQuery:
    def __init__(self, rows):
        self._rows = list(rows)

    def order_by(self, *args, **kwargs):
        return self

    def limit(self, n):
        self._rows = self._rows[:n]
        return self

    def all(self):
        return self._rows


class _FakeRunBatchSession:
    """Fake session used by _iter_source_rows: `.query(model_cls)` returns rows
    configured for that model class. `_existing_source_hash` is monkeypatched
    directly in these tests rather than faked through this session's query chain,
    since it targets a column expression (`LessonTranslation.source_hash`), not a
    full model class."""

    def __init__(self, rows_by_model: dict):
        self._rows_by_model = rows_by_model

    def query(self, model_cls):
        return _FakeSourceQuery(self._rows_by_model.get(model_cls, []))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _make_session_factory(rows_by_model: dict):
    def factory():
        return _FakeRunBatchSession(rows_by_model)
    return factory


def _lesson_content_rows(n: int):
    return [
        _FakeSourceRow(id=i, title=f"Title {i}", content_body=f"Body {i}")
        for i in range(1, n + 1)
    ]


def _lesson_rows(n: int):
    return [
        _FakeSourceRow(id=i, title=f"Lesson Title {i}", summary=f"Lesson Summary {i}")
        for i in range(1, n + 1)
    ]


class TestRunBatchDryRun:
    def test_dry_run_never_calls_translate_or_upsert(self):
        rows = _lesson_content_rows(2)
        session_factory = _make_session_factory({LessonContent: rows})

        with patch("scripts.translate_lessons.translate_text") as mocked_translate, patch(
            "scripts.translate_lessons.upsert_translation"
        ) as mocked_upsert, patch(
            "scripts.translate_lessons._existing_source_hash", return_value=None
        ):
            summary = run_batch(
                languages=["urdu", "farsi"],
                entity_types=["lesson_content"],
                limit=None,
                dry_run=True,
                model_name="sonnet",
                session_factory=session_factory,
            )

        mocked_translate.assert_not_called()
        mocked_upsert.assert_not_called()
        # 2 rows x 2 fields (title, content_body) = 4 items per language
        assert summary == {"lesson_content": {"urdu": 4, "farsi": 4}}

    def test_limit_caps_items_processed(self):
        rows = _lesson_rows(5)
        session_factory = _make_session_factory({Lesson: rows})

        with patch("scripts.translate_lessons.translate_text") as mocked_translate, patch(
            "scripts.translate_lessons.upsert_translation"
        ) as mocked_upsert, patch(
            "scripts.translate_lessons._existing_source_hash", return_value=None
        ):
            summary = run_batch(
                languages=["urdu"],
                entity_types=["lesson"],
                limit=1,
                dry_run=True,
                model_name="sonnet",
                session_factory=session_factory,
            )

        mocked_translate.assert_not_called()
        mocked_upsert.assert_not_called()
        # 1 row (limit) x 2 fields (title, summary) = 2 items
        assert summary == {"lesson": {"urdu": 2}}


class TestRunBatchStaleness:
    def test_unchanged_source_hash_is_skipped(self):
        row = _FakeSourceRow(id=1, title="Same Title", content_body="Same Body")
        session_factory = _make_session_factory({LessonContent: [row]})

        title_hash = source_text_hash("Same Title")

        def fake_existing_hash(session, entity_type, entity_id, field, language):
            if field == "title":
                return title_hash  # matches computed hash -> stale check says "unchanged"
            return None  # content_body has no existing row -> needs translation

        with patch(
            "scripts.translate_lessons.translate_text", return_value="translated"
        ) as mocked_translate, patch(
            "scripts.translate_lessons.upsert_translation"
        ) as mocked_upsert, patch(
            "scripts.translate_lessons._existing_source_hash", side_effect=fake_existing_hash
        ):
            summary = run_batch(
                languages=["urdu"],
                entity_types=["lesson_content"],
                limit=None,
                dry_run=False,
                model_name="sonnet",
                session_factory=session_factory,
            )

        # Only content_body needed translation (title was skipped as unchanged)
        assert summary == {"lesson_content": {"urdu": 1}}
        mocked_translate.assert_called_once()
        mocked_upsert.assert_called_once()
        _, upsert_kwargs = mocked_upsert.call_args
        assert upsert_kwargs["field"] == "content_body"
        assert upsert_kwargs["source_hash"] == source_text_hash("Same Body")

    def test_changed_source_hash_is_retranslated(self):
        row = _FakeSourceRow(id=1, title="New Title", content_body="Same Body")
        session_factory = _make_session_factory({LessonContent: [row]})

        with patch(
            "scripts.translate_lessons.translate_text", return_value="translated"
        ) as mocked_translate, patch(
            "scripts.translate_lessons.upsert_translation"
        ) as mocked_upsert, patch(
            "scripts.translate_lessons._existing_source_hash", return_value="stale-hash-does-not-match"
        ):
            summary = run_batch(
                languages=["urdu"],
                entity_types=["lesson_content"],
                limit=None,
                dry_run=False,
                model_name="sonnet",
                session_factory=session_factory,
            )

        assert summary == {"lesson_content": {"urdu": 2}}
        assert mocked_translate.call_count == 2
        assert mocked_upsert.call_count == 2


class TestRunBatchLivePath:
    def test_live_path_calls_translate_and_upsert_per_row_field_language(self):
        rows = _lesson_rows(2)
        session_factory = _make_session_factory({Lesson: rows})

        with patch(
            "scripts.translate_lessons.translate_text", return_value="translated"
        ) as mocked_translate, patch(
            "scripts.translate_lessons.upsert_translation"
        ) as mocked_upsert, patch(
            "scripts.translate_lessons._existing_source_hash", return_value=None
        ):
            summary = run_batch(
                languages=["urdu", "farsi"],
                entity_types=["lesson"],
                limit=None,
                dry_run=False,
                model_name="sonnet",
                session_factory=session_factory,
            )

        # 2 rows x 2 fields x 2 languages = 8 combinations
        assert summary == {"lesson": {"urdu": 4, "farsi": 4}}
        assert mocked_translate.call_count == 8
        assert mocked_upsert.call_count == 8

        rows_by_id = {row.id: row for row in rows}
        for call in mocked_upsert.call_args_list:
            _, kwargs = call
            source_row = rows_by_id[kwargs["entity_id"]]
            source_text = getattr(source_row, kwargs["field"])
            assert kwargs["source_hash"] == source_text_hash(source_text)


def test_strip_added_title_markdown_removes_bold_wrapper() -> None:
    from scripts.translate_lessons import strip_added_title_markdown

    assert strip_added_title_markdown(
        field="title", source="Proving Divine Justice", translated="**Prouver la Justice Divine**"
    ) == "Prouver la Justice Divine"


def test_strip_added_title_markdown_keeps_bodies_and_source_bold() -> None:
    from scripts.translate_lessons import strip_added_title_markdown

    assert strip_added_title_markdown(
        field="content_body", source="x", translated="**bold** body"
    ) == "**bold** body"
    assert strip_added_title_markdown(
        field="title", source="**Already bold**", translated="**Déjà gras**"
    ) == "**Déjà gras**"
    # Plain-text fields: inline emphasis the source lacks is now removed too.
    assert strip_added_title_markdown(field="title", source="A", translated="Mid **b** c") == "Mid b c"


def test_strip_added_title_markdown_heading_and_runaway_paragraph() -> None:
    from scripts.translate_lessons import strip_added_title_markdown

    assert strip_added_title_markdown(
        field="title", source="Qiyamah", translated="# القيامة\n\n**القيامة** هي الحياة ..."
    ) == "القيامة"
    assert strip_added_title_markdown(
        field="title", source="Qiyamah", translated="# **Qiyamah**"
    ) == "Qiyamah"


# ================================================================
# Validation layer (2026-12-15 iOS integration findings)
# ================================================================

from scripts.translate_lessons import (  # noqa: E402
    REASON_ADDED_MARKDOWN,
    REASON_EMPTY,
    REASON_MULTI_PARAGRAPH,
    REASON_PREAMBLE,
    REASON_QUESTION,
    REASON_REFUSAL,
    REASON_TOO_LONG,
    REASON_TOO_SHORT,
    REASON_VERDICT,
    InvalidTranslationError,
    TRANSLATION_SYSTEM_PROMPT,
    apply_markdown_cleanup,
    audit_translations,
    delete_invalid_translations,
    evaluate_translation,
    strip_added_markdown,
    summarize_findings,
    validate_translation,
    write_audit_csv,
)

Q121 = "According to the lesson, why is it logically impossible for the universe to have created itself from nothing?"
Q121_AR_GOOD = "وفقًا للدرس، لماذا يستحيل منطقيًا أن يكون الكون قد خلق نفسه من العدم؟"
# Real stored failure: a paragraph ANSWERING the question (506 chars, no question mark).
Q121_AR_ANSWER = (
    "يستحيل منطقيًا أن يكون الكون قد خلق نفسه من العدم، لأن ذلك يقتضي أن يكون الكون موجودًا "
    "قبل وجوده ليتمكن من إيجاد نفسه، وهذا تناقض صريح؛ فالمعدوم لا يملك وجودًا حتى يمنحه لغيره "
    "أو لنفسه. "
) * 3
Q122 = (
    "Imam Ali states that whoever describes God has limited Him. "
    "Which of the following best captures the reasoning behind this conclusion?"
)
Q122_AR_GOOD = (
    "يقول الإمام علي إن من وصف الله فقد حدّه. "
    "أي مما يلي يُعبّر على أفضل وجه عن المنطق الكامن وراء هذا الاستنتاج؟"
)
Q124_AR_REFUSAL = (
    "لا أملك نص الدرس المرجعي المذكور في السؤال لأقوم بترجمته. يرجى تزويدي بالنص الكامل."
)


def _v(field, language, source, translated):
    return validate_translation(field=field, language=language, source=source, translated=translated)


class TestRefusalDetection:
    def test_real_arabic_refusal_q124(self):
        assert REASON_REFUSAL in _v("prompt", "arabic", Q121, Q124_AR_REFUSAL)

    def test_native_refusals_each_language(self):
        src = "Because it would encourage laziness in all students equally"
        cases = {
            "german": "Ich kann diesen Satzfragment leider nicht sinnvoll übersetzen, da mir der Kontext fehlt.",
            "french": "Je n'ai pas de texte à traduire dans votre message. Merci de me fournir le contenu.",
            "arabic": "لا يوجد نص وارد للترجمة. يرجى تزويدي بالنص المطلوب ترجمته.",
            "farsi": "بر اساس نقش تعیین‌شده‌ام، من صرفاً مترجم متون آموزشی هستم.",
            "urdu": "براہ کرم مکمل متن فراہم کریں تاکہ میں ترجمہ کر سکوں۔",
            "bahasa melayu": "Maaf, saya tidak dapat memproses permintaan ini.",
        }
        for lang, text in cases.items():
            assert REASON_REFUSAL in _v("choice_text", lang, src, text), lang

    def test_no_false_positive_on_real_translations(self):
        assert _v("prompt", "arabic", Q121, Q121_AR_GOOD) == []
        assert _v("prompt", "arabic", Q122, Q122_AR_GOOD) == []
        assert _v("choice_text", "german", "Because it would encourage laziness",
                  "Weil es Faulheit fördern würde") == []
        # A body that legitimately says "please"/"text" in prose is not a refusal.
        body = "## Titel\n\nDer Text des Korans ruft die Gläubigen auf, Gerechtigkeit zu üben."
        assert _v("content_body", "german", "## Title\n\nThe text of the Qur'an calls believers to justice.", body) == []

    def test_leaked_source_markers_are_rejected(self):
        assert REASON_REFUSAL in _v("title", "french", "Justice", "<<<BEGIN_SOURCE>>> Justice")


class TestVerdictDetection:
    SRC = "The Qur'an treats justice and worship as equally important but entirely separate domains"

    def test_verdict_openers_rejected(self):
        assert REASON_VERDICT in _v("choice_text", "arabic", self.SRC, "هذا ليس صحيحًا؛ فالقرآن يربط بينهما.")
        assert REASON_VERDICT in _v("choice_text", "french", self.SRC, "**Faux.** Le Coran relie la justice et le culte.")
        assert REASON_VERDICT in _v("choice_text", "urdu", self.SRC, "یہ بات درست نہیں کہ قرآن عدل اور عبادت کو الگ کرتا ہے")

    def test_source_starting_with_verdict_word_is_allowed(self):
        assert REASON_VERDICT not in _v("choice_text", "french", "False, because God is just", "Faux. car Dieu est juste")

    def test_not_applied_to_bodies(self):
        assert REASON_VERDICT not in _v("content_body", "french", "## A\n\nFalse claims abound.", "Faux. Les fausses affirmations abondent.")


class TestQuestionPreservation:
    def test_answer_instead_of_question_rejected_q121(self):
        reasons = _v("prompt", "arabic", Q121, Q121_AR_ANSWER)
        assert REASON_QUESTION in reasons
        assert REASON_TOO_LONG in reasons

    def test_q122_full_question_accepted(self):
        assert REASON_QUESTION not in _v("prompt", "arabic", Q122, Q122_AR_GOOD)

    def test_truncated_question_rejected(self):
        truncated = "يقول الإمام علي إن من وصف الله فقد حدّه."
        assert REASON_QUESTION in _v("prompt", "arabic", Q122, truncated)

    def test_language_appropriate_marks_and_trailing_decoration(self):
        assert _v("prompt", "farsi", "Why?", "چرا؟") == []
        assert _v("prompt", "urdu", "Why?", "کیوں?") == []
        assert _v("prompt", "french", "What is 'adl?", "Qu'est-ce que *'adl* ? »") == []
        assert _v("prompt", "german", "Why?\"", "Warum?\"") == []
        # Arabic question mark is not a Latin-script question mark
        assert REASON_QUESTION in _v("prompt", "german", "Why?", "Warum؟")

    def test_statement_source_not_checked(self):
        src = "The lesson attributes this disparity primarily to"
        assert REASON_QUESTION not in _v("prompt", "french", src, "La leçon attribue cette disparité principalement à")


class TestLengthRatio:
    def test_short_field_latin_window(self):
        src = "Because it would violate the principle of equality"  # 51 chars
        assert REASON_TOO_LONG in _v("choice_text", "german", src, "x" * 200)
        assert REASON_TOO_SHORT in _v("choice_text", "german", src, "Weil")
        assert _v("choice_text", "german", src, "Weil es das Prinzip der Gleichheit verletzen würde") == []

    def test_rtl_compactness_allowed(self):
        # Real stored row: Farsi title at ratio 0.44 is a correct translation.
        src = "The Middle Way: Between Predestination and Absolute Delegation"
        assert _v("title", "farsi", src, "میانه‌روی: میان جبر و تفویض") == []

    def test_short_source_slack(self):
        assert _v("title", "urdu", "Allah", "اللہ سبحانہ و تعالیٰ") == []
        assert _v("choice_text", "german", "Yes", "Ja") == []

    def test_long_field_window(self):
        src = "## A\n\n" + "word " * 200
        assert _v("content_body", "french", src, "## A\n\n" + "mot " * 230) == []
        assert REASON_TOO_SHORT in _v("content_body", "french", src, "## A\n\nmot")
        assert REASON_TOO_LONG in _v("content_body", "arabic", src, "## A\n\n" + "كلمة " * 600)

    def test_empty(self):
        assert _v("title", "urdu", "Justice", "   ") == [REASON_EMPTY]


class TestMultiParagraph:
    def test_choice_with_commentary_rejected(self):
        src = "Any sincere believer may intercede for others regardless of divine authorization"
        raw = "**Faux.**\n\nTout croyant sincère ne peut pas intercéder pour autrui sans autorisation divine."
        cleaned, reasons = evaluate_translation(field="choice_text", language="french", source=src, raw=raw)
        assert REASON_MULTI_PARAGRAPH in reasons
        assert REASON_VERDICT in reasons

    def test_summary_with_added_heading_rejected(self):
        src = "This lesson introduces Divine Justice as one of the five Roots of Religion."
        raw = "# مقدمة عن العدل الإلهي\n\nيقدّم هذا الدرس العدل بوصفه أحد أصول الدين الخمسة."
        assert REASON_MULTI_PARAGRAPH in _v("summary", "arabic", src, raw)

    def test_multi_paragraph_source_allows_multi_paragraph_output(self):
        src = "Para one.\n\nPara two."
        assert REASON_MULTI_PARAGRAPH not in _v("summary", "french", src, "Paragraphe un.\n\nParagraphe deux.")

    def test_title_runaway_paragraph_is_salvaged_by_cleanup(self):
        cleaned, reasons = evaluate_translation(
            field="title", language="arabic", source="Qiyamah",
            raw="# القيامة\n\n**القيامة** هي الحياة بعد الموت ...",
        )
        assert reasons == []
        assert cleaned == "القيامة"


class TestStripAddedMarkdown:
    def test_choice_text_bold_wrapper_removed(self):
        assert strip_added_markdown(
            field="choice_text",
            source="Composite beings are perceptible by the senses",
            translated="**الموجودات المركّبة مُدركة بالحواس**",
        ) == "الموجودات المركّبة مُدركة بالحواس"

    def test_prompt_heading_removed(self):
        assert strip_added_markdown(field="prompt", source="Why?", translated="# لماذا؟") == "لماذا؟"

    def test_internal_bold_spans_removed_when_source_has_none(self):
        assert strip_added_markdown(
            field="choice_text", source="a and b", translated="**a** et **b**"
        ) == "a et b"

    def test_source_bold_kept(self):
        assert strip_added_markdown(field="choice_text", source="**x**", translated="**y**") == "**y**"

    def test_summary_is_plain_text(self):
        assert strip_added_markdown(field="summary", source="x", translated="**y**") == "y"


class TestStripAddedInlineEmphasis:
    FARSI_SRC = (
        "An introduction to the foundational beliefs of Islam — tawhid, adl, nubuwwah, "
        "imamah and maad — and why they matter."
    )
    FARSI_OUT = (
        "مقدمه‌ای بر باورهای بنیادین اسلام — *tawhid*، *adl*، *nubuwwah*، *imamah* و "
        "*maad* — و اهمیت آن‌ها."
    )

    def test_farsi_tree_summary_example(self):
        assert strip_added_markdown(
            field="summary", source=self.FARSI_SRC, translated=self.FARSI_OUT
        ) == (
            "مقدمه‌ای بر باورهای بنیادین اسلام — tawhid، adl، nubuwwah، imamah و "
            "maad — و اهمیت آن‌ها."
        )

    def test_source_has_emphasis_translation_kept(self):
        src = "The principle of *'adl* (justice) is central."
        out = "مبدأ *'adl* (العدل) أساسي."
        assert strip_added_markdown(field="prompt", source=src, translated=out) == out

    def test_bold_mid_sentence(self):
        assert strip_added_markdown(
            field="choice_text",
            source="Allah is One and has no partner",
            translated="Allah est **Unique** et n'a pas d'associé",
        ) == "Allah est Unique et n'a pas d'associé"

    def test_mixed_rtl_punctuation_and_arabic_script_terms(self):
        out = "اصول دین: *توحید*، *عدل*، __نبوت__؛ _امامت_ و **معاد**؟"
        assert strip_added_markdown(
            field="prompt", source="Principles: tawhid, adl, nubuwwah; imamah and maad?",
            translated=out,
        ) == "اصول دین: توحید، عدل، نبوت؛ امامت و معاد؟"

    def test_arabic_proclitic_before_emphasis(self):
        assert strip_added_markdown(
            field="summary", source="divine justice and prophethood",
            translated="العدل الإلهي و*النبوة*.",
        ) == "العدل الإلهي والنبوة."
        # A proclitic-looking letter inside a word is not a word start.
        out = "قبل*نص*"
        assert strip_added_markdown(field="summary", source="x", translated=out) == out

    def test_transliteration_apostrophe_kept(self):
        assert strip_added_markdown(
            field="title", source="'Adl: Divine Justice", translated="*'Adl* : la justice divine"
        ) == "'Adl : la justice divine"
        assert strip_added_markdown(
            field="title", source="'Adl and Imamah", translated="'Adl et l'Imamat"
        ) == "'Adl et l'Imamat"

    def test_footnote_and_lone_asterisks_untouched(self):
        for out in (
            "Allah* est Un",
            "* note de bas de page",
            "2 * 3 * 4",
            "a*b*c",
            "Allah* et Muhammad*",
            "الله* واحد",
        ):
            assert strip_added_markdown(field="choice_text", source="x y z", translated=out) == out

    def test_underscores_only_at_word_boundaries(self):
        for out in ("snake_case_name", "file_name_here", "_ leading", "a _ b _ c"):
            assert strip_added_markdown(field="choice_text", source="x y z", translated=out) == out
        assert strip_added_markdown(
            field="choice_text", source="x y z", translated="le mot _tawhid_ ici"
        ) == "le mot tawhid ici"

    def test_content_body_and_explanation_untouched(self):
        body = "## Tawhid\n\nThe **oneness** of *Allah* and _adl_."
        assert strip_added_markdown(field="content_body", source="Tawhid", translated=body) == body
        assert strip_added_markdown(field="explanation", source="x", translated="*y*") == "*y*"

    def test_title_alias_still_exported(self):
        from scripts.translate_lessons import strip_added_title_markdown
        assert strip_added_title_markdown is strip_added_markdown


class TestPromptStrengthened:
    def test_system_prompt_forbids_answering_and_context_requests(self):
        prompt = TRANSLATION_SYSTEM_PROMPT.format(language="arabic")
        assert "NEVER answer it" in prompt
        assert "NEVER ask for more context" in prompt
        assert "CRITICAL RELIGIOUS-SENSITIVITY RULE" in prompt  # rest intact


class TestTranslateTextValidation:
    def _results(self, *outs):
        return [SimpleNamespace(returncode=0, stdout=o, stderr="") for o in outs]

    def test_retries_answer_then_accepts_question(self):
        with patch("scripts.translate_lessons.subprocess.run",
                   side_effect=self._results(Q121_AR_ANSWER, Q121_AR_GOOD)) as run:
            out = translate_text(model="sonnet", text=Q121, language="arabic", field="prompt")
        assert out == Q121_AR_GOOD
        assert run.call_count == 2

    def test_returns_cleaned_text(self):
        with patch("scripts.translate_lessons.subprocess.run",
                   side_effect=self._results("**Gleichheit aller Menschen**")):
            out = translate_text(model="sonnet", text="Equality of all people", language="german", field="choice_text")
        assert out == "Gleichheit aller Menschen"

    def test_persistent_invalid_raises_and_run_batch_skips_upsert(self):
        row = _FakeSourceRow(id=1, title="T", content_body="Body text")
        factory = _make_session_factory({LessonContent: [row]})
        with patch("scripts.translate_lessons.translate_text",
                   side_effect=InvalidTranslationError("nope")), patch(
            "scripts.translate_lessons.upsert_translation"
        ) as up, patch("scripts.translate_lessons._existing_source_hash", return_value=None):
            run_batch(languages=["urdu"], entity_types=["lesson_content"], limit=None,
                      dry_run=False, model_name="sonnet", session_factory=factory)
        up.assert_not_called()

    def test_run_batch_passes_field(self):
        row = _FakeSourceRow(id=1, title="T", content_body="Body")
        factory = _make_session_factory({LessonContent: [row]})
        with patch("scripts.translate_lessons.translate_text", return_value="x") as tr, patch(
            "scripts.translate_lessons.upsert_translation"
        ), patch("scripts.translate_lessons._existing_source_hash", return_value=None):
            run_batch(languages=["urdu"], entity_types=["lesson_content"], limit=None,
                      dry_run=False, model_name="sonnet", session_factory=factory)
        assert sorted(c.kwargs["field"] for c in tr.call_args_list) == ["content_body", "title"]


# ================================================================
# Audit mode (mock session)
# ================================================================


class _FakeDeleteUpdateQuery:
    def __init__(self, log, op_holder):
        self._log = log

    def filter(self, *args):
        return self

    def delete(self, synchronize_session=False):
        self._log.append("delete")
        return 1

    def update(self, values, synchronize_session=False):
        self._log.append(("update", list(values.values())[0]))
        return 1


class _FakeWriteSession:
    def __init__(self, log):
        self.log = log

    def query(self, *a):
        return _FakeDeleteUpdateQuery(self.log, None)

    def commit(self):
        self.log.append("commit")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _tr(entity_type, entity_id, field, language, text):
    return SimpleNamespace(entity_type=entity_type, entity_id=entity_id, field=field,
                           language=language, translated_text=text)


def _audit_fixture():
    sources = {
        ("quiz_question", 121, "prompt"): Q121,
        ("quiz_question", 122, "prompt"): Q122,
        ("quiz_question", 124, "prompt"): Q121,
        ("quiz_choice", 7, "choice_text"): "Composite beings are perceptible by the senses",
        ("hikmah_tree", 7, "summary"): TestStripAddedInlineEmphasis.FARSI_SRC,
    }
    translations = [
        _tr("quiz_question", 121, "prompt", "arabic", Q121_AR_ANSWER),
        _tr("quiz_question", 122, "prompt", "arabic", Q122_AR_GOOD),
        _tr("quiz_question", 124, "prompt", "arabic", Q124_AR_REFUSAL),
        _tr("quiz_choice", 7, "choice_text", "arabic", "**الموجودات المركّبة مُدركة بالحواس**"),
        _tr("quiz_choice", 999, "choice_text", "arabic", "orphan -- source gone"),
        _tr("hikmah_tree", 7, "summary", "farsi", TestStripAddedInlineEmphasis.FARSI_OUT),
    ]
    return sources, translations


class TestAudit:
    def _run(self):
        sources, translations = _audit_fixture()
        with patch("scripts.translate_lessons._load_sources", return_value=sources), patch(
            "scripts.translate_lessons._load_translations", return_value=translations
        ):
            return audit_translations(
                session_factory=lambda: _FakeWriteSession([]),
                entity_types=["quiz_question", "quiz_choice"], languages=["arabic"],
            )

    def test_findings(self):
        findings = {(f["entity_type"], f["entity_id"]): f for f in self._run()}
        assert set(findings) == {
            ("quiz_question", 121), ("quiz_question", 124), ("quiz_choice", 7), ("hikmah_tree", 7)
        }
        assert findings[("quiz_question", 121)]["reason"] == REASON_QUESTION
        assert not findings[("quiz_question", 121)]["fixable"]
        assert REASON_REFUSAL in findings[("quiz_question", 124)]["all_reasons"]
        choice = findings[("quiz_choice", 7)]
        assert choice["fixable"] and choice["reason"] == REASON_ADDED_MARKDOWN
        assert choice["cleaned_text"] == "الموجودات المركّبة مُدركة بالحواس"
        tree = findings[("hikmah_tree", 7)]
        assert tree["fixable"] and tree["reason"] == REASON_ADDED_MARKDOWN
        assert "*" not in tree["cleaned_text"] and "tawhid، adl" in tree["cleaned_text"]

    def test_summary_and_csv(self, tmp_path):
        findings = self._run()
        counts = summarize_findings(findings)
        assert counts[("quiz_question", "prompt", "arabic", REASON_QUESTION)] == 2
        assert counts[("quiz_choice", "choice_text", "arabic", REASON_ADDED_MARKDOWN)] == 1
        assert counts[("hikmah_tree", "summary", "farsi", REASON_ADDED_MARKDOWN)] == 1
        path = tmp_path / "audit.csv"
        write_audit_csv(findings, str(path))
        text = path.read_text(encoding="utf-8")
        assert text.splitlines()[0].startswith("entity_type,entity_id,field,language,reason")
        assert "cleaned_text" not in text.splitlines()[0]
        assert len(text.strip().splitlines()) == 5

    def test_audit_is_read_only(self):
        log: list = []
        sources, translations = _audit_fixture()
        with patch("scripts.translate_lessons._load_sources", return_value=sources), patch(
            "scripts.translate_lessons._load_translations", return_value=translations
        ):
            audit_translations(session_factory=lambda: _FakeWriteSession(log),
                               entity_types=["quiz_question"], languages=["arabic"])
        assert log == []

    def test_delete_invalid_requires_confirmation_and_skips_fixable(self, capsys):
        findings = self._run()
        log: list = []
        n = delete_invalid_translations(findings, session_factory=lambda: _FakeWriteSession(log),
                                        input_fn=lambda _: "no")
        assert n == 0 and log == []
        assert "2 row(s) will be DELETED" in capsys.readouterr().out
        n = delete_invalid_translations(findings, session_factory=lambda: _FakeWriteSession(log),
                                        input_fn=lambda _: "yes")
        assert n == 2 and log == ["delete", "delete", "commit"]

    def test_apply_cleanup_rewrites_only_fixable(self):
        findings = self._run()
        log: list = []
        n = apply_markdown_cleanup(findings, session_factory=lambda: _FakeWriteSession(log), assume_yes=True)
        assert n == 2
        assert log[0] == ("update", "الموجودات المركّبة مُدركة بالحواس")
        assert log[1][0] == "update" and "*" not in log[1][1]
        assert log[2] == "commit"

    def test_cli_flags(self):
        args = parse_args(["--audit", "--output", "x.csv", "--languages", "arabic"])
        assert args.audit and args.output == "x.csv"
        assert not args.delete_invalid and not args.apply_cleanup and not args.yes
        args = parse_args(["--audit", "--delete-invalid", "--apply-cleanup", "--yes"])
        assert args.delete_invalid and args.apply_cleanup and args.yes


class TestMetaPreamble:
    SRC = "Describing God through separate, distinct attributes implies internal division and composition"
    # Real stored row: Arabic quiz_choice (question 123, choice B).
    AR_490 = (
        "لا يمكنني تنفيذ هذا الطلب. يبدو أن النص المُقدَّم هو جملة إنجليزية واحدة تحتاج إلى ترجمة، "
        "وسأقوم بترجمتها بأمانة كما هي، دون إضافة أو حذف أو تعليق:\n\n"
        "وصف الله من خلال صفات منفصلة ومتمايزة يستلزم انقسامًا وتركيبًا داخليًا"
    )

    def test_real_arabic_preamble_row_flagged_by_refusal_preamble_and_shape(self):
        cleaned, reasons = evaluate_translation(field="choice_text", language="arabic", source=self.SRC, raw=self.AR_490)
        assert REASON_REFUSAL in reasons
        assert REASON_PREAMBLE in reasons
        assert REASON_MULTI_PARAGRAPH in reasons

    def test_preambles_in_each_language(self):
        body = "\n\nX Y Z translated"
        cases = {
            "french": "Voici la traduction :",
            "german": "Hier ist die Übersetzung:",
            "bahasa melayu": "Berikut ialah terjemahan:",
            "arabic": "إليك الترجمة:",
            "farsi": "این جمله را به فارسی برمی‌گردانم:",
            "urdu": "اس کا ترجمہ درج ذیل ہے:",
        }
        for lang, pre in cases.items():
            assert REASON_PREAMBLE in _v("choice_text", lang, self.SRC, pre + body), lang
        assert REASON_PREAMBLE in _v("title", "german", "Justice", "Here is the translation: Gerechtigkeit")

    def test_single_line_preamble_without_blank_line(self):
        out = "این متن ترجمه می‌شود: قرآن، عدالت و عبادت را به یک اندازه مهم می‌داند"
        assert REASON_PREAMBLE in _v("choice_text", "farsi", self.SRC, out)

    def test_malay_which_of_the_following_is_not_a_preamble(self):
        src = "The lesson identifies four causes. Which of the following best explains them?"
        out = "Pelajaran ini mengenal pasti empat punca. Antara yang berikut, yang manakah paling baik menerangkannya?"
        assert _v("prompt", "bahasa melayu", src, out) == []

    def test_body_mentioning_translation_later_is_not_a_preamble(self):
        src = "## Revelation\n\nThe translation of meaning: a note on terms."
        out = "## Wahyu\n\nTerjemahan: makna istilah dibincangkan di sini."
        assert REASON_PREAMBLE not in _v("content_body", "bahasa melayu", src, out)
