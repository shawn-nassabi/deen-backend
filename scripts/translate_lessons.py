"""
Offline batch MT job: translate hikmah-tree lessons, lesson content pages, and quiz
questions/choices into the `lesson_translations` Postgres sidecar table (DEE-69),
across the 6 canonical languages.

This is the lesson/quiz/hikmah-tree sibling of `scripts/translate_references_claude_cli.py`
(DEE-67). Source text lives entirely in Postgres (not Pinecone) -- this job enumerates
the 5 source tables directly via SQLAlchemy. It reuses verbatim the claude-CLI
`translate_text()` subprocess logic (`claude -p --model ... --system-prompt ...
--safe-mode --tools "" --no-session-persistence`, non-zero/empty-output handling,
`CLAUDE_TIMEOUT_SECONDS`), so translations run on your authenticated Claude Code
subscription (OAuth) and consume no Anthropic API credits.

This is a re-runnable, idempotent, human-triggered CLI tool -- it is NEVER invoked by
application code, a route, or CI. Idempotency is enforced via `source_hash` (sha256 of
the live source text): an item+language whose stored hash matches the current source
text is skipped; a changed source is re-translated and the row is overwritten via
`Session.merge()`.

Qur'an-preservation disposition (DEE-69 Task 1 finding -- see
`db/models/lesson_translations.py`'s docstring for the full investigation): unlike
DEE-67's `DISABLED_REF_TYPES` structural exclusion, this job has NO reliable per-row
Qur'an marker to key a structural exclusion filter on (`lesson_content.content_type`
is constrained to `{'text','quiz'}` by `scripts/hikmah_generation/upsert_hikmah_tree.py`'s
`VALID_CONTENT_TYPES` validator, has no `tags` column, and embedded Qur'anic verses are
inlined within `content_body`/`explanation` prose rather than isolated in dedicated
rows). Qur'an preservation is therefore enforced SOLELY via the hardened
`TRANSLATION_SYSTEM_PROMPT` below (mechanism 2) -- a documented residual risk, not a
structural guarantee; flagged for the team's coarse offline dev sample-review process
(see memory `dee63-translation-review-workflow`) before enabling any language in
production.

Requirements:
    - The local `claude` CLI must be installed and logged in to your Claude Code
      subscription (verify with a quick `claude -p "hi"`).
    - `DATABASE_URL` must point to a REAL Postgres instance -- source text is read
      from and translations are written to Postgres directly.
    - `alembic upgrade head` must have been run once so the `lesson_translations`
      table exists before this script's writes will succeed.

Usage:
    python scripts/translate_lessons.py --dry-run --limit 5   # preview counts, no CLI/DB writes
    python scripts/translate_lessons.py --entity-type lesson_content --languages urdu --limit 5   # small live sample
    python scripts/translate_lessons.py   # full corpus x all 5 entity types x all 6 languages (only after sampling looks correct)
    python scripts/translate_lessons.py --audit --output audit.csv   # read-only validation report of stored rows
    python scripts/translate_lessons.py --audit --apply-cleanup      # rewrite rows whose only problem is added markdown
    python scripts/translate_lessons.py --audit --delete-invalid     # delete invalid rows so a re-run regenerates them

Every translation is validated before it is stored (see validate_translation): refusals /
meta-responses in all 6 languages, verdicts on quiz options, questions that were answered
instead of translated, script-aware length-ratio bounds, and extra paragraphs on
single-paragraph fields. Plain-text fields (titles, summaries, quiz prompts/choices) also
have any markdown the source lacks -- including inline *emphasis* -- removed before storing
(strip_added_markdown). Invalid output is retried up to MAX_TRANSLATION_ATTEMPTS times and
otherwise skipped (logged, row left missing) -- an invalid translation is never stored.
"""
from __future__ import annotations

import argparse
import csv
import logging
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

# Add project root to sys.path (required for local imports)
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from core.languages import TRANSLATION_LANGUAGES
from core.logging_config import setup_logging
from core.utils import source_text_hash
from db.models.hikmah_trees import HikmahTree
from db.models.lesson_content import LessonContent
from db.models.lesson_page_quiz_choices import LessonPageQuizChoice
from db.models.lesson_page_quiz_questions import LessonPageQuizQuestion
from db.models.lesson_translations import LessonTranslation
from db.models.lessons import Lesson
from db.session import SessionLocal

setup_logging()
logger = logging.getLogger(__name__)

# ------------------------------------------------------------------ #
# Constants
# ------------------------------------------------------------------ #

# Canonical list lives in core/languages.py (shared with the API language validation).
SUPPORTED_LANGUAGES = list(TRANSLATION_LANGUAGES)

# The LOCKED translatable-surfaces table (DEE-69 CONTEXT.md decision 2).
ENTITY_FIELD_MAP = {
    "lesson": (Lesson, ["title", "summary"]),
    "lesson_content": (LessonContent, ["title", "content_body"]),
    "quiz_question": (LessonPageQuizQuestion, ["prompt", "explanation"]),
    "quiz_choice": (LessonPageQuizChoice, ["choice_text"]),
    "hikmah_tree": (HikmahTree, ["title", "summary"]),
}
ENTITY_TYPE_CHOICES = list(ENTITY_FIELD_MAP.keys())

# Model alias passed to `claude --model`. "sonnet" resolves to the latest Sonnet.
# Overridable via --model (accepts an alias like "opus"/"haiku" or a full model id).
DEFAULT_MODEL = "sonnet"

# Per-call wall-clock cap for the `claude` subprocess. Each invocation launches the full
# CLI plus one model turn, so this is generous (matches the reference sample's 10 min).
CLAUDE_TIMEOUT_SECONDS = 600

TRANSLATION_SYSTEM_PROMPT = (
    "You are a faithful, literal translator of Islamic educational lesson and quiz "
    "content for Twelver Shia learners into {language}. "
    "The entire input you receive is the complete and only text to translate; it may "
    "be a title, a short summary, a single sentence, a fragment, or a full multi-"
    "section lesson. Translate exactly what you are given, whatever it is. NEVER ask "
    "for more text, NEVER state that the text is missing, incomplete, or only a "
    "summary/description, NEVER describe or comment on the input, and NEVER output "
    "anything other than the translation itself. If the input is short, your "
    "translation is short. "
    "The input may also be a standalone quiz question or a single answer option that "
    "refers to 'the lesson', 'the text', or a passage that is NOT included with it -- "
    "this is expected and fine. Do NOT ask for that lesson or passage, do NOT attempt "
    "to answer the question, and do NOT assess whether any statement is correct, "
    "complete, or well-formed. Translate the exact words you are given even if they "
    "appear standalone, incomplete, or factually incorrect -- every input is "
    "translatable. "
    "Preserve all meaning, terminology, honorifics, and the Twelver Shia theological "
    "framing of the source text exactly. Do not add interpretation, commentary, "
    "opinion, or fatwa-like guidance of your own. Do not omit or summarize any part "
    "of the text. "
    "Preserve all Markdown formatting (headings, bold, italic, lists, blockquotes) "
    "and any romanized/Latin-script transliterations of Arabic terms (for example "
    "*'adl*, *Usul al-Din*) EXACTLY as they appear in the source -- do NOT convert a "
    "Latin-script transliteration into {language}'s script, and do not alter or drop "
    "the surrounding Markdown markers. "
    "Return ONLY the translated text, with no preamble, explanation, or "
    "additional commentary. "
    "If the input is a question, your output is that same question translated into "
    "{language}, still ending with a question mark -- NEVER answer it, explain it, or "
    "replace it with a statement. If the input is a quiz answer option, translate it "
    "as-is -- NEVER say whether it is true or false. NEVER ask for more context. "
    "Do not add Markdown (headings, bold, italic/emphasis asterisks or underscores) "
    "that the source does not have.\n\n"
    "CRITICAL RELIGIOUS-SENSITIVITY RULE: if the source text contains any Qur'anic "
    "verses (Ayat) quoted in Arabic script, you MUST preserve that Qur'anic Arabic "
    "text EXACTLY character-for-character in its original script -- NEVER translate, "
    "transliterate, paraphrase, or alter it in any way. Translate only the surrounding "
    "prose, explanation, and commentary into {language}. This rule is absolute and "
    "takes priority over completeness of translation.\n\n"
    "The text to translate is provided delimited between the markers <<<BEGIN_SOURCE>>> "
    "and <<<END_SOURCE>>>. Translate ONLY the text between those markers into {language}, "
    "and do NOT include the markers themselves in your output."
)


# ------------------------------------------------------------------ #
# CLI / client setup
# ------------------------------------------------------------------ #

def parse_args(argv=None) -> argparse.Namespace:
    """Parse CLI arguments for the batch translation job."""
    parser = argparse.ArgumentParser(
        description="Batch-translate hikmah-tree lessons/quiz content into "
        "lesson_translations via the local `claude` CLI (Claude Code subscription)"
    )
    parser.add_argument(
        "--languages",
        default=",".join(SUPPORTED_LANGUAGES),
        help="Comma-separated list of target languages (default: all 6 canonical languages)",
    )
    parser.add_argument(
        "--entity-type",
        choices=ENTITY_TYPE_CHOICES + ["all"],
        default="all",
        help="Which entity type to translate (default: all)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview counts only; never call the claude CLI or write to the database",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Cap number of source rows enumerated per entity_type, for sampling",
    )
    parser.add_argument(
        "--audit",
        action="store_true",
        help="Read-only: validate every stored translation against its live source and "
        "report failures (no claude CLI calls, no writes unless --delete-invalid / "
        "--apply-cleanup is also given)",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="With --audit: write the findings to this CSV path",
    )
    parser.add_argument(
        "--delete-invalid",
        action="store_true",
        help="With --audit: DELETE rows that fail validation (not merely fixable markdown) "
        "so a normal re-run regenerates them. Prints the rows first and asks for "
        "confirmation unless --yes",
    )
    parser.add_argument(
        "--apply-cleanup",
        action="store_true",
        help="With --audit: rewrite in place rows whose ONLY problem is added markdown "
        "(# heading / **bold** wrapper / runaway extra lines on a one-line source). "
        "Prints the rows first and asks for confirmation unless --yes",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the interactive confirmation for --delete-invalid / --apply-cleanup",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Model passed to `claude --model` and stored in the DB model column "
        f"(default: {DEFAULT_MODEL})",
    )
    return parser.parse_args(argv)


def _resolve_enabled_entity_types(entity_type_arg: str) -> list[str]:
    """Resolve the requested `--entity-type` CLI arg into the enabled subset of
    ENTITY_TYPE_CHOICES.

    Deliberately has no `DISABLED_*` filtering step (unlike
    `translate_references_claude_cli.py`'s `DISABLED_REF_TYPES`), because the Qur'an
    carve-out here operates at the prompt level (mechanism 2, see module docstring),
    not by excluding whole entity types.
    """
    return ENTITY_TYPE_CHOICES if entity_type_arg == "all" else [entity_type_arg]


def _preflight_claude_cli() -> None:
    """Verify the local `claude` CLI is available on PATH before a live run.

    This job constructs NO Anthropic client and reads no API key: translation is
    performed by shelling out to `claude -p`, which authenticates via your Claude Code
    subscription (no API credits are consumed).
    """
    if shutil.which("claude") is None:
        raise RuntimeError(
            "The `claude` CLI was not found on PATH. This batch job translates by shelling "
            "out to the local Claude Code CLI (`claude -p`), which uses your Claude Code "
            "subscription instead of API credits. Install the CLI and log in "
            '(verify with `claude -p "hi"`) before running.'
        )


# ------------------------------------------------------------------ #
# Translation + upsert
# ------------------------------------------------------------------ #

# Conservative refusal/meta-response signatures. These phrases appear ONLY when the model
# declines to translate -- asking for "the lesson"/"the text", apologizing, or editorializing
# on a quiz distractor -- and never inside a faithful translation of lesson/quiz content, so
# a match means the output is not a usable translation and the call is retried (see
# translate_text). Kept multi-word/specific to avoid false positives on legitimate content:
# each was checked against the full stored corpus (DEE-69 audit, 2026-12-15) for hits on
# real lesson/quiz text before being added.
REFUSAL_SIGNATURES = (
    # English
    "i notice this statement", "i should flag", "i cannot translate", "was not provided",
    "not provided to me", "please provide the", "please share the", "i apologize, but",
    "no text was provided", "cannot process this request", "it seems you have",
    "i don't have the lesson", "i do not have the lesson", "i don't have access to the",
    "<<<begin_source>>>", "<<<end_source>>>",
    # German
    "wurde mir nicht", "liegt mir nicht vor", "bitte teilen sie mir", "bitte senden sie mir",
    "kein text zur übersetzung", "es tut mir leid, aber", "nicht sinnvoll übersetzen",
    "da mir der kontext fehlt", "ich kann diesen", "bitte stellen sie mir", "bitte gib mir",
    # French
    "voici la traduction", "il semble que vous", "veuillez fournir", "veuillez me fournir",
    "je ne peux pas traduire", "je ne dispose pas du texte", "je n'ai pas accès au texte",
    "je n'ai pas de texte", "merci de me fournir", "je suis prêt à traduire",
    # Bahasa Melayu
    "maaf, saya", "maaf, tetapi", "maaf, tiada", "sila berikan teks", "sila kongsikan",
    "tidak dapat memproses", "tidak dapat mengesan", "tiada teks untuk", "tidak diberikan dalam mesej",
    # Arabic
    "لا أملك نص", "لا يمكنني تنفيذ", "لا أستطيع ترجمة", "لا يمكنني ترجمة", "يرجى تزويدي",
    "يرجى تقديم النص", "لم يتم تقديم النص", "النص المرجعي", "لا يوجد نص",
    "لم يقدَّم لي", "لم يُقدَّم لي", "لم يقدم لي", "الرجاء تزويدي", "لم يتم تزويدي",
    # Farsi / Urdu
    "این متن به نظر می‌رسد", "ارائه نکرده", "لطفاً متن", "گنجانده نشده",
    "صرفاً مترجم", "وظیفه‌ام", "درخواست ترجمه",
    "معذرت خواہ", "متن درکار", "فراہم نہیں کیا گیا", "فراہم کریں تاکہ", "براہ کرم مکمل",
    "میرا کام صرف",
)

# Meta preambles announcing the translation ("Here is the translation:", "این جمله را به
# فارسی برمی‌گردانم:") -- often followed by the real translation after a blank line.
# Matched against the FIRST LINE of the output only, so a lesson body that later
# discusses "translation" in prose is unaffected. Malay "berikut" alone is NOT a
# signature: "Antara yang berikut" ("which of the following") is real quiz wording.
META_PREAMBLE_SIGNATURES = (
    # English
    "here is the translation", "here's the translation", "translation:", "translated text:",
    # German
    "hier ist die übersetzung", "hier ist dennoch", "übersetzung:",
    # French
    "voici la traduction", "traduction :", "traduction:",
    # Bahasa Melayu
    "berikut ialah terjemahan", "berikut adalah terjemahan", "inilah terjemahan", "terjemahan:",
    # Arabic
    "إليك الترجمة", "فيما يلي الترجمة", "وسأقوم بترجمتها", "الترجمة:", "الترجمة :",
    # Farsi
    "این جمله را به فارسی", "این جمله را برای ترجمه", "این متن ترجمه می‌شود",
    "ترجمه:", "ترجمه :", "ترجمهٔ آن", "ترجمه‌ی آن",
    # Urdu
    "ترجمہ یہ ہے", "اس کا ترجمہ", "ذیل میں ترجمہ", "ترجمہ:", "ترجمہ :",
)

# Verdict-style openers: the model judging a quiz option ("False.", "This is not correct;
# the Qur'an actually...") instead of translating it. Matched only at the START of the
# translation, and only when the source itself does not open with a verdict word, so a
# real option like "False -- ..." is still translatable.
META_VERDICT_PREFIXES = (
    "false.", "**false", "this is incorrect", "this is not correct", "this statement is",
    "faux.", "**faux", "c'est faux", "cette affirmation est",
    "falsch.", "**falsch", "diese aussage ist",
    "salah.", "**salah", "pernyataan ini", "ini tidak betul", "ini tidak benar",
    "هذا ليس صحيح", "هذا غير صحيح", "هذه العبارة", "خطأ.", "**خطأ",
    "این درست نیست", "این عبارت", "نادرست.", "**نادرست",
    "یہ بات درست نہیں", "یہ درست نہیں", "یہ بیان", "غلط۔", "**غلط",
)
_SOURCE_VERDICT_OPENERS = ("false", "true", "incorrect", "correct", "this ", "not ")

# Re-invoke count when the CLI returns an invalid output (refusal/meta-response, answer
# instead of question, runaway length, ...) instead of a translation. These failures are
# non-deterministic, so a couple of retries clears almost all of them.
MAX_TRANSLATION_ATTEMPTS = 4

# Scripts: Arabic/Farsi/Urdu are written far more compactly than the English source
# (observed median char ratio ~0.7-0.95, titles down to ~0.44), Latin-script targets run
# longer (median ~1.1-1.3, with glossed transliterations like "(*'adl*)" up to ~2.0 on
# short choices). Calibrated against all 1,668 stored rows (2026-12-15): the windows
# below sit outside every legitimate translation seen, while answers-instead-of-questions
# (ratios 3-26x) and truncations fall outside them.
RTL_LANGUAGES = frozenset({"arabic", "farsi", "urdu"})

# Short single-unit fields: (min_ratio, max_ratio) per script family.
SHORT_FIELD_RATIO_BOUNDS = {"rtl": (0.35, 2.2), "latin": (0.55, 2.6)}
# Long markdown bodies translate very consistently (0.68-1.2 observed); the window is
# looser than the data only to tolerate Qur'anic Arabic kept verbatim / glosses.
LONG_FIELD_RATIO_BOUNDS = {"rtl": (0.4, 1.8), "latin": (0.6, 2.0)}
LONG_FIELDS = frozenset({"content_body", "explanation"})
# Absolute slack (chars) on the upper bound, so a 6-char source like "Allah" may still
# legitimately gain an honorific; lower bound is skipped for sources this short.
RATIO_ABS_SLACK_CHARS = 25
RATIO_MIN_SOURCE_CHARS = 15

# Plain-text single-unit fields: rendered without markdown, one line/paragraph.
PLAIN_SINGLE_LINE_FIELDS = frozenset({"title", "prompt", "choice_text"})
# Every field the mobile app renders as a plain <Text> (no markdown renderer), so any
# emphasis marker shows up literally: hikmah_tree title/summary (TreeCard, tree header),
# lesson title (lesson list/header), quiz prompt/choice_text (LessonQuizPage), plus
# lesson.summary and lesson_content.title, which are plain prose with no markdown in the
# source. content_body (WebView via showdown) and explanation keep their markdown.
PLAIN_TEXT_FIELDS = PLAIN_SINGLE_LINE_FIELDS | frozenset({"summary"})

# Inline emphasis the model adds inside plain-text values ("*tawhid*", "**bold**",
# "_x_", "__x__"). Delimiters must hug non-space text and sit at word boundaries
# (\w is Unicode-aware, so Arabic/Farsi/Urdu letters count as word chars), which leaves
# footnote markers ("Allah*"), lone asterisks ("* note"), arithmetic ("2 * 3") and
# snake_case/identifiers alone.
# An opening asterisk must start a word -- or follow a one-letter Arabic-script proclitic
# that itself starts the word (و/ف/ب/ل/ک, e.g. "و*النبوة*"), which Arabic/Farsi/Urdu
# attach without a space.
_ASTERISK_OPEN = r"(?:(?<![\w*])|(?<=(?<!\w)[\u0648\u0641\u0628\u0644\u06a9]))"
_INLINE_EMPHASIS_PATTERNS = (
    re.compile(_ASTERISK_OPEN + r"\*\*(?=[^\s*])([^\n]+?)(?<=[^\s*])\*\*(?![\w*])"),
    re.compile(_ASTERISK_OPEN + r"\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*(?![\w*])"),
    re.compile(r"(?<!\w)__(?=[^\s_])([^\n]+?)(?<=[^\s_])__(?!\w)"),
    re.compile(r"(?<!\w)_(?=[^\s_])([^_\n]+?)(?<=[^\s_])_(?!\w)"),
)


def _has_inline_emphasis(text: str) -> bool:
    return any(p.search(text or "") for p in _INLINE_EMPHASIS_PATTERNS)


def strip_added_inline_emphasis(*, source: str, translated: str) -> str:
    """Remove inline emphasis markers from `translated` (keeping the inner text) unless
    the source itself uses emphasis, in which case the translation mirrors it and is
    left alone."""
    if _has_inline_emphasis(source):
        return translated
    out = translated
    for pattern in _INLINE_EMPHASIS_PATTERNS:
        out = pattern.sub(r"\1", out)
    return out
# Fields where an extra paragraph means the model answered/commented rather than
# translated, when the source is a single paragraph. (Titles are excluded: their
# known failure is a runaway paragraph after a good title line, which the markdown
# cleanup's first-line rule fixes deterministically.)
SINGLE_PARAGRAPH_FIELDS = frozenset({"prompt", "choice_text", "summary"})

QUESTION_MARKS = {"rtl": ("?", "؟", "？"), "latin": ("?", "？")}
_TRAILING_DECORATION = " \t\r\n\"'”’»«*_)"

# Validator reason codes (also the CSV `reason` values for --audit).
REASON_REFUSAL = "refusal"
REASON_PREAMBLE = "meta_preamble"
REASON_VERDICT = "verdict_instead_of_translation"
REASON_QUESTION = "question_not_preserved"
REASON_TOO_LONG = "length_ratio_too_long"
REASON_TOO_SHORT = "length_ratio_too_short"
REASON_MULTI_PARAGRAPH = "multi_paragraph"
REASON_EMPTY = "empty"
# Not a validation failure: the stored text has markdown the source lacks, and the
# deterministic cleanup (strip_added_markdown) fixes it in place (--apply-cleanup).
REASON_ADDED_MARKDOWN = "added_markdown_fixable"


class InvalidTranslationError(RuntimeError):
    """Raised when every attempt produced an output that failed validation."""


def _script_family(language: str) -> str:
    return "rtl" if language.strip().lower() in RTL_LANGUAGES else "latin"


def _looks_like_refusal(text: str) -> bool:
    """True if `text` matches a known refusal/meta-response signature (not a translation)."""
    low = text.lower()
    return any(sig in low for sig in REFUSAL_SIGNATURES)


def _has_meta_preamble(*, source: str, translated: str) -> bool:
    """True if the output's first line announces a translation (and the source's
    first line does not contain the same wording)."""
    first = next((ln for ln in (translated or "").strip().splitlines() if ln.strip()), "").lower()
    src_first = next((ln for ln in (source or "").strip().splitlines() if ln.strip()), "").lower()
    return any(sig in first and sig not in src_first for sig in META_PREAMBLE_SIGNATURES)


def _looks_like_verdict(*, source: str, translated: str) -> bool:
    """True if the translation opens by judging the source (e.g. "False." / "This is
    not correct; ...") while the source itself does not open with a verdict word."""
    src = (source or "").strip().lower()
    if src.startswith(_SOURCE_VERDICT_OPENERS):
        return False
    out = (translated or "").strip().lower()
    return out.startswith(META_VERDICT_PREFIXES)


def _ends_with_question(text: str, marks: tuple[str, ...]) -> bool:
    return (text or "").rstrip(_TRAILING_DECORATION).endswith(marks)


def _has_blank_line(text: str) -> bool:
    return re.search(r"\n[ \t]*\n", (text or "").strip()) is not None


def validate_translation(*, field: str, language: str, source: str, translated: str) -> list[str]:
    """Return the list of reason codes for which `translated` is NOT an acceptable
    translation of `source` (empty list == valid). Checks are cheap and deterministic:
    refusal/meta signatures, translation preambles, verdict openers, question preservation, script-aware
    length-ratio bounds, and single-paragraph shape for single-unit fields.

    `translated` should be the text that would be stored (i.e. after
    strip_added_markdown), except that the multi-paragraph check is meant for raw
    model output -- run_batch therefore validates the raw output for shape and the
    cleaned output for everything else via evaluate_translation()."""
    src = (source or "").strip()
    out = (translated or "").strip()
    if not out:
        return [REASON_EMPTY]

    reasons: list[str] = []
    family = _script_family(language)

    if _looks_like_refusal(out):
        reasons.append(REASON_REFUSAL)
    if _has_meta_preamble(source=src, translated=out):
        reasons.append(REASON_PREAMBLE)
    if field in PLAIN_SINGLE_LINE_FIELDS and _looks_like_verdict(source=src, translated=out):
        reasons.append(REASON_VERDICT)

    if _ends_with_question(src, ("?",)) and not _ends_with_question(out, QUESTION_MARKS[family]):
        reasons.append(REASON_QUESTION)

    if field in SINGLE_PARAGRAPH_FIELDS and not _has_blank_line(src) and _has_blank_line(out):
        reasons.append(REASON_MULTI_PARAGRAPH)

    bounds = LONG_FIELD_RATIO_BOUNDS if field in LONG_FIELDS else SHORT_FIELD_RATIO_BOUNDS
    lo, hi = bounds[family]
    src_len, out_len = len(src), len(out)
    if src_len:
        if out_len > hi * src_len + RATIO_ABS_SLACK_CHARS:
            reasons.append(REASON_TOO_LONG)
        elif src_len >= RATIO_MIN_SOURCE_CHARS and out_len < lo * src_len:
            reasons.append(REASON_TOO_SHORT)
    return reasons


def evaluate_translation(
    *, field: str, language: str, source: str, raw: str
) -> tuple[str, list[str]]:
    """Clean `raw` model output and validate it. Returns (cleaned_text, reasons):
    reasons is empty iff cleaned_text is safe to store.

    If a single-paragraph field came back as several paragraphs, the model answered or
    commented, so the first-line cleanup must NOT salvage it: the raw output is
    validated (so ratio reasons describe what the model actually returned) and the row
    is rejected. Otherwise the cleaned text is validated."""
    cleaned = strip_added_markdown(field=field, source=source, translated=raw)
    if field in SINGLE_PARAGRAPH_FIELDS and not _has_blank_line(source) and _has_blank_line(raw):
        reasons = validate_translation(field=field, language=language, source=source, translated=raw)
        if REASON_MULTI_PARAGRAPH not in reasons:
            reasons.append(REASON_MULTI_PARAGRAPH)
        return cleaned, reasons
    reasons = validate_translation(field=field, language=language, source=source, translated=cleaned)
    return cleaned, reasons


def _invoke_claude(*, model: str, text: str, system_prompt: str) -> str:
    """Single `claude -p` invocation. Raises on non-zero exit, timeout, or empty output."""
    result = subprocess.run(
        [
            "claude",
            "-p",
            "--model",
            model,
            # Full-replace system prompt -> a clean literal translator, none of Claude
            # Code's default agentic framing.
            "--system-prompt",
            system_prompt,
            # Skip CLAUDE.md / skills / plugins / hooks (subscription auth stays normal).
            "--safe-mode",
            # Disable all built-in tools -> pure text generation, no tool/permission surface.
            "--tools",
            "",
            "--no-session-persistence",
        ],
        # Delimit the source so the model never mistakes lesson/quiz content (e.g. a
        # question that says "According to the lesson...") for an instruction to answer.
        input=f"<<<BEGIN_SOURCE>>>\n{text}\n<<<END_SOURCE>>>",
        capture_output=True,
        text=True,
        timeout=CLAUDE_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"claude CLI exited {result.returncode}: {result.stderr.strip()[:500]}"
        )
    translated = result.stdout.strip()
    if not translated:
        raise RuntimeError("claude CLI returned empty output")
    return translated


def strip_added_markdown(*, field: str, source: str, translated: str) -> str:
    """Plain-text fields (PLAIN_TEXT_FIELDS) are rendered without markdown. For those
    the model sometimes adds markdown the source does not have: inline emphasis
    (``*x*``, ``**x**``, ``_x_``, ``__x__``) anywhere in the value, and -- for the
    single-line fields (title, prompt, choice_text) -- a ``# `` heading marker or a
    whole generated paragraph after a one-line source. Remove that added markup,
    keeping the inner text. Markdown body fields (content_body, explanation) are left
    untouched."""
    if field not in PLAIN_TEXT_FIELDS:
        return translated
    src = (source or "").strip()
    out = (translated or "").strip()
    if field in PLAIN_SINGLE_LINE_FIELDS:
        if "\n" not in src:
            out = next((line.strip() for line in out.splitlines() if line.strip()), out)
        if out.startswith("#") and not src.startswith("#"):
            out = out.lstrip("#").strip()
        if (
            not src.startswith("**")
            and out.startswith("**")
            and out.endswith("**")
            and len(out) > 4
            and "**" not in out[2:-2]
        ):
            out = out[2:-2].strip()
    return strip_added_inline_emphasis(source=src, translated=out).strip()


# Backwards-compatible name (pre-generalisation, title-only callers).
strip_added_title_markdown = strip_added_markdown


def translate_text(
    *,
    model: str,
    text: str,
    language: str,
    field: Optional[str] = None,
) -> str:
    """Translate a single piece of lesson/quiz text into `language` by shelling out to
    the local `claude` CLI in print mode, and return the cleaned, VALIDATED translation.

    Uses the Claude Code subscription (OAuth), not the Anthropic API -- no API credits are
    consumed. Raises on non-zero exit, timeout, or empty output.

    Every output is passed through evaluate_translation() (markdown cleanup + refusal /
    verdict / question-preservation / length-ratio / single-paragraph validators). An
    invalid output is re-attempted up to MAX_TRANSLATION_ATTEMPTS times (these failures
    are flaky); if every attempt is invalid this raises InvalidTranslationError so the
    caller logs + skips the item (leaving a gap a later re-run fills) rather than
    committing a non-translation. `field` defaults to a generic short field when the
    caller does not know it (refusal/question checks still apply).
    """
    system_prompt = TRANSLATION_SYSTEM_PROMPT.format(language=language)
    eff_field = field or "text"
    raw = ""
    reasons: list[str] = []
    for attempt in range(1, MAX_TRANSLATION_ATTEMPTS + 1):
        raw = _invoke_claude(model=model, text=text, system_prompt=system_prompt)
        cleaned, reasons = evaluate_translation(
            field=eff_field, language=language, source=text, raw=raw
        )
        if not reasons:
            return cleaned
        logger.warning(
            "Invalid translation (field=%s, language=%s, reasons=%s, attempt=%d/%d); retrying",
            eff_field, language, ",".join(reasons), attempt, MAX_TRANSLATION_ATTEMPTS,
        )
    raise InvalidTranslationError(
        f"claude CLI kept returning an invalid translation after {MAX_TRANSLATION_ATTEMPTS} "
        f"attempts (field={eff_field}, language={language}, reasons={','.join(reasons)}): "
        f"{raw[:150]!r}"
    )

def upsert_translation(
    session_factory,
    *,
    entity_type: str,
    entity_id: int,
    field: str,
    language: str,
    translated_text: str,
    model_name: str,
    source_hash: str,
) -> None:
    """Idempotent upsert of a single translated row, keyed by the composite PK."""
    with session_factory() as db:
        row = LessonTranslation(
            entity_type=entity_type,
            entity_id=entity_id,
            field=field,
            language=language,
            translated_text=translated_text,
            source="mt",
            translated_at=datetime.now(timezone.utc),
            model=model_name,
            source_hash=source_hash,
        )
        db.merge(row)
        db.commit()


# ------------------------------------------------------------------ #
# Corpus enumeration
# ------------------------------------------------------------------ #

def _iter_source_rows(
    session, entity_type: str, *, limit: Optional[int] = None
) -> Iterator[tuple[int, str, str]]:
    """Yield (entity_id, field, text) tuples for every translatable field of every
    source row for `entity_type`, ordered by id, capped at `limit` rows (if given)."""
    model_cls, fields = ENTITY_FIELD_MAP[entity_type]
    query = session.query(model_cls).order_by(model_cls.id.asc())
    if limit is not None:
        query = query.limit(limit)

    for row in query.all():
        for field in fields:
            text = getattr(row, field, None)
            if not text:
                continue
            yield (row.id, field, text)


def _existing_source_hash(
    session, entity_type: str, entity_id: int, field: str, language: str
) -> Optional[str]:
    """Return the stored `source_hash` for an existing translation row, or None if no
    row exists yet."""
    return (
        session.query(LessonTranslation.source_hash)
        .filter(
            LessonTranslation.entity_type == entity_type,
            LessonTranslation.entity_id == entity_id,
            LessonTranslation.field == field,
            LessonTranslation.language == language,
        )
        .scalar()
    )


# ------------------------------------------------------------------ #
# Batch runner
# ------------------------------------------------------------------ #

def run_batch(
    *,
    languages: list[str],
    entity_types: list[str],
    limit: Optional[int],
    dry_run: bool,
    model_name: str,
    session_factory,
) -> dict:
    """Run the batch translation job. Returns a nested summary dict
    {entity_type: {language: count}} of items that were (or, on --dry-run, would be)
    translated. Items already up to date (source_hash matches) are NOT counted. One
    bad item/language never aborts the whole run.

    Unlike the Pinecone-sourced reference script, `--dry-run` here still performs real
    (read-only) Postgres queries to enumerate rows and check staleness -- Postgres IS
    the source, so a dry-run with zero DB reads is not possible; only `translate_text`
    (claude CLI) and `upsert_translation` (writes) are skipped.
    """
    summary: dict[str, dict[str, int]] = {
        entity_type: {lang: 0 for lang in languages} for entity_type in entity_types
    }

    for entity_type in entity_types:
        with session_factory() as session:
            for entity_id, field, text in _iter_source_rows(session, entity_type, limit=limit):
                computed_hash = source_text_hash(text)

                for language in languages:
                    try:
                        existing_hash = _existing_source_hash(
                            session, entity_type, entity_id, field, language
                        )
                        if existing_hash == computed_hash:
                            continue

                        summary[entity_type][language] += 1
                        if dry_run:
                            continue

                        # Cleaned + validated (raises after MAX_TRANSLATION_ATTEMPTS invalid
                        # outputs -> logged below, row left missing for a later re-run).
                        translated = translate_text(
                            model=model_name, text=text, language=language, field=field
                        )
                        upsert_translation(
                            session_factory,
                            entity_type=entity_type,
                            entity_id=entity_id,
                            field=field,
                            language=language,
                            translated_text=translated,
                            model_name=model_name,
                            source_hash=computed_hash,
                        )
                    except Exception:
                        logger.error(
                            "Failed to translate/upsert entity_type=%s entity_id=%s field=%s language=%s",
                            entity_type,
                            entity_id,
                            field,
                            language,
                            exc_info=True,
                        )

    return summary


# ------------------------------------------------------------------ #
# Audit (read-only) + opt-in remediation
# ------------------------------------------------------------------ #

AUDIT_CSV_COLUMNS = [
    "entity_type", "entity_id", "field", "language", "reason", "all_reasons",
    "source_len", "translation_len", "source_preview", "translation_preview",
]
_PREVIEW_CHARS = 160


def _preview(text: Optional[str]) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= _PREVIEW_CHARS else flat[: _PREVIEW_CHARS - 1] + "…"


def _load_sources(session, entity_types: list[str]) -> dict[tuple[str, int, str], str]:
    """{(entity_type, entity_id, field): source_text} for every translatable field."""
    sources: dict[tuple[str, int, str], str] = {}
    for entity_type in entity_types:
        for entity_id, field, text in _iter_source_rows(session, entity_type):
            sources[(entity_type, entity_id, field)] = text
    return sources


def _load_translations(session, entity_types: list[str], languages: list[str]) -> list:
    """All stored LessonTranslation rows for the given entity types and languages."""
    return (
        session.query(LessonTranslation)
        .filter(
            LessonTranslation.entity_type.in_(entity_types),
            LessonTranslation.language.in_(languages),
        )
        .order_by(
            LessonTranslation.entity_type,
            LessonTranslation.entity_id,
            LessonTranslation.field,
            LessonTranslation.language,
        )
        .all()
    )


def audit_translations(
    *, session_factory, entity_types: list[str], languages: list[str]
) -> list[dict]:
    """Read-only: validate every stored translation with the same validators used at
    write time. Returns one finding dict per row that is invalid OR fixable by the
    markdown cleanup. `reason` is the primary reason; `fixable` is True only when the
    row's sole problem is added markdown (then `cleaned_text` holds the fix).
    Rows whose source row/field no longer exists are skipped (orphans are not this
    tool's concern)."""
    findings: list[dict] = []
    with session_factory() as session:
        sources = _load_sources(session, entity_types)
        rows = _load_translations(session, entity_types, languages)
    for row in rows:
        source = sources.get((row.entity_type, row.entity_id, row.field))
        if not source:
            continue
        stored = row.translated_text or ""
        cleaned, reasons = evaluate_translation(
            field=row.field, language=row.language, source=source, raw=stored
        )
        fixable = not reasons and cleaned != stored.strip()
        if fixable:
            reasons = [REASON_ADDED_MARKDOWN]
        if not reasons:
            continue
        findings.append(
            {
                "entity_type": row.entity_type,
                "entity_id": row.entity_id,
                "field": row.field,
                "language": row.language,
                "reason": reasons[0],
                "all_reasons": ";".join(reasons),
                "source_len": len(source.strip()),
                "translation_len": len(stored.strip()),
                "source_preview": _preview(source),
                "translation_preview": _preview(stored),
                "fixable": fixable,
                "cleaned_text": cleaned if fixable else None,
            }
        )
    return findings


def summarize_findings(findings: list[dict]) -> dict[tuple[str, str, str, str], int]:
    """Counts keyed by (entity_type, field, language, reason) -- every reason of a row
    is counted, so a row failing two validators appears under both."""
    counts: dict[tuple[str, str, str, str], int] = {}
    for f in findings:
        for reason in f["all_reasons"].split(";"):
            key = (f["entity_type"], f["field"], f["language"], reason)
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def write_audit_csv(findings: list[dict], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=AUDIT_CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(findings)


def _row_filter(entity_type: str, entity_id: int, field: str, language: str):
    return (
        LessonTranslation.entity_type == entity_type,
        LessonTranslation.entity_id == entity_id,
        LessonTranslation.field == field,
        LessonTranslation.language == language,
    )


def _confirm(prompt: str, *, assume_yes: bool, input_fn=input) -> bool:
    if assume_yes:
        return True
    return input_fn(f"{prompt} Type 'yes' to proceed: ").strip().lower() == "yes"


def delete_invalid_translations(
    findings: list[dict], *, session_factory, assume_yes: bool = False, input_fn=input
) -> int:
    """DELETE every non-fixable finding's row (so the source_hash gate lets a normal
    re-run regenerate it). Prints every target row first; asks for confirmation unless
    assume_yes. Returns the number of rows deleted."""
    targets = [f for f in findings if not f["fixable"]]
    print(f"--delete-invalid: {len(targets)} row(s) will be DELETED:")
    for f in targets:
        print(
            f"  {f['entity_type']} {f['entity_id']} {f['field']} {f['language']} "
            f"[{f['all_reasons']}] {f['translation_preview'][:80]!r}"
        )
    if not targets or not _confirm("Delete these rows?", assume_yes=assume_yes, input_fn=input_fn):
        print("Nothing deleted.")
        return 0
    deleted = 0
    with session_factory() as db:
        for f in targets:
            deleted += (
                db.query(LessonTranslation)
                .filter(*_row_filter(f["entity_type"], f["entity_id"], f["field"], f["language"]))
                .delete(synchronize_session=False)
            )
        db.commit()
    print(f"Deleted {deleted} row(s).")
    return deleted


def apply_markdown_cleanup(
    findings: list[dict], *, session_factory, assume_yes: bool = False, input_fn=input
) -> int:
    """Rewrite in place (translated_text only; source_hash/model untouched) every row
    whose sole problem is added markdown. Prints old -> new first; asks for confirmation
    unless assume_yes. Returns the number of rows updated."""
    targets = [f for f in findings if f["fixable"]]
    print(f"--apply-cleanup: {len(targets)} row(s) will be rewritten:")
    for f in targets:
        print(
            f"  {f['entity_type']} {f['entity_id']} {f['field']} {f['language']}: "
            f"{f['translation_preview'][:60]!r} -> {_preview(f['cleaned_text'])[:60]!r}"
        )
    if not targets or not _confirm("Rewrite these rows?", assume_yes=assume_yes, input_fn=input_fn):
        print("Nothing rewritten.")
        return 0
    updated = 0
    with session_factory() as db:
        for f in targets:
            updated += (
                db.query(LessonTranslation)
                .filter(*_row_filter(f["entity_type"], f["entity_id"], f["field"], f["language"]))
                .update({LessonTranslation.translated_text: f["cleaned_text"]}, synchronize_session=False)
            )
        db.commit()
    print(f"Rewrote {updated} row(s).")
    return updated


def run_audit(args, *, languages: list[str], entity_types: list[str], session_factory) -> list[dict]:
    findings = audit_translations(
        session_factory=session_factory, entity_types=entity_types, languages=languages
    )
    counts = summarize_findings(findings)
    invalid = sum(1 for f in findings if not f["fixable"])
    print(f"Audit: {len(findings)} flagged row(s) ({invalid} invalid, {len(findings) - invalid} fixable markdown)")
    for (entity_type, field, language, reason), n in counts.items():
        print(f"  {entity_type:<14} {field:<13} {language:<14} {reason:<32} {n}")
    if args.output:
        write_audit_csv(findings, args.output)
        print(f"Wrote {args.output}")
    if args.apply_cleanup:
        apply_markdown_cleanup(findings, session_factory=session_factory, assume_yes=args.yes)
    if args.delete_invalid:
        delete_invalid_translations(findings, session_factory=session_factory, assume_yes=args.yes)
    return findings


def main() -> None:
    args = parse_args()
    languages = [lang.strip().lower() for lang in args.languages.split(",") if lang.strip()]
    entity_types = _resolve_enabled_entity_types(args.entity_type)

    if (args.delete_invalid or args.apply_cleanup or args.output) and not args.audit:
        raise SystemExit("--delete-invalid / --apply-cleanup / --output require --audit")
    if args.audit:
        run_audit(args, languages=languages, entity_types=entity_types, session_factory=SessionLocal)
        return

    if not args.dry_run:
        _preflight_claude_cli()

    summary = run_batch(
        languages=languages,
        entity_types=entity_types,
        limit=args.limit,
        dry_run=args.dry_run,
        model_name=args.model,
        session_factory=SessionLocal,
    )
    logger.info("Batch complete: %s", summary)


if __name__ == "__main__":
    main()
