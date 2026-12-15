"""Canonical app display languages (DEE-63).

The mobile app sends one of these strings as `language` (query param on the
lesson/hikmah/quiz read routes, body field on the primer and Ask Deen routes).
`TRANSLATION_LANGUAGES` is the list the translation batch jobs
(scripts/translate_lessons.py, scripts/translate_references*.py) iterate over;
it used to be duplicated in each script and now lives here only.
"""

from typing import Annotated, Any

from pydantic import BeforeValidator

DEFAULT_LANGUAGE = "english"

# Every non-English language the app offers. Order is the batch jobs' default order.
TRANSLATION_LANGUAGES: tuple[str, ...] = (
    "arabic",
    "farsi",
    "urdu",
    "german",
    "bahasa melayu",
    "french",
)

APP_LANGUAGES: tuple[str, ...] = (DEFAULT_LANGUAGE, *TRANSLATION_LANGUAGES)

# Display names used inside LLM instructions ("Write in Bahasa Melayu").
LANGUAGE_DISPLAY_NAMES: dict[str, str] = {
    "english": "English",
    "arabic": "Arabic",
    "farsi": "Farsi (Persian)",
    "urdu": "Urdu",
    "german": "German",
    "bahasa melayu": "Bahasa Melayu (Malay)",
    "french": "French",
}


def normalize_app_language(value: Any) -> str:
    """Return the canonical lower-case language name, or raise ValueError.

    Matching is case-insensitive and ignores surrounding whitespace. None or an
    empty string means the default (English). Anything outside APP_LANGUAGES is
    rejected, which FastAPI/Pydantic turn into a 422.
    """
    if value is None:
        return DEFAULT_LANGUAGE
    if not isinstance(value, str):
        raise ValueError("language must be a string")
    normalized = " ".join(value.split()).lower()
    if not normalized:
        return DEFAULT_LANGUAGE
    if normalized not in APP_LANGUAGES:
        raise ValueError(
            f"Unsupported language {value!r}. Supported: {', '.join(APP_LANGUAGES)}"
        )
    return normalized


def is_default_language(language: str | None) -> bool:
    """True when `language` means English (the stored source language)."""
    return (language or DEFAULT_LANGUAGE).strip().lower() == DEFAULT_LANGUAGE


def language_display_name(language: str) -> str:
    return LANGUAGE_DISPLAY_NAMES.get(language, language.title())


# Use as a Pydantic field / FastAPI param type: validates + normalizes, 422 otherwise.
AppLanguage = Annotated[str, BeforeValidator(normalize_app_language)]
