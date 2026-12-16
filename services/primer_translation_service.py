"""Baseline primer translation with a per-(lesson, language) cache (DEE-63).

The baseline primer ("key points to know before this lesson" bullets plus a
small glossary) is authored once in English and stored on `lessons`
(`baseline_primer_bullets`, `baseline_primer_glossary`). For any other app
language this module returns a translation, cached in the DEE-69
`lesson_translations` sidecar table:

    entity_type = "lesson", entity_id = lessons.id, language = <app language>
    field = "baseline_primer_bullets"   translated_text = JSON array of strings
    field = "baseline_primer_glossary"  translated_text = JSON object {term: definition}
    source_hash = sha256 of the canonical JSON of the English value

A cached row is used only while its source_hash matches the live English
value, so editing the English primer invalidates every translation of it.
On a miss the English is translated on demand with SMALL_LLM (JSON-schema
output, DEE-72 rules) and the result is upserted.

Contract: never raises. Any failure (DB, LLM, refusal, malformed output)
returns the English values, so the endpoint can never 500 because of
translation.

These two fields are NOT in scripts/translate_lessons.py's ENTITY_FIELD_MAP:
the batch job never generates them, and `--audit` skips them cleanly (it only
audits rows whose (entity_type, field) has a source in that map). The
read-time overlay (services/lesson_translation_service.apply_translations)
always passes explicit `fields`, so these rows never leak into lesson titles.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from core.chat_models import bind_json_schema, get_multilingual_small_model
from core.languages import is_default_language
from core.llm_response import parse_structured
from core.prompt_templates import baseline_primer_translation_messages
from core.utils import source_text_hash
from db.models.lesson_translations import LessonTranslation

logger = logging.getLogger(__name__)

ENTITY_TYPE = "lesson"
BULLETS_FIELD = "baseline_primer_bullets"
GLOSSARY_FIELD = "baseline_primer_glossary"


class _GlossaryEntry(BaseModel):
    term: str
    definition: str


class BaselinePrimerTranslation(BaseModel):
    bullets: List[str]
    glossary: List[_GlossaryEntry]


_model = None


def _get_model():
    """Lazily built so importing this module needs no API key (tests patch it)."""
    global _model
    if _model is None:
        _model = get_multilingual_small_model()
    return _model


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _decode_bullets(text: str, expected_len: int) -> Optional[List[str]]:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    if (
        isinstance(value, list)
        and len(value) == expected_len
        and all(isinstance(item, str) and item.strip() for item in value)
    ):
        return value
    return None


def _decode_glossary(text: str, expected_len: int) -> Optional[Dict[str, str]]:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return None
    if (
        isinstance(value, dict)
        and len(value) == expected_len
        and all(isinstance(k, str) and isinstance(v, str) and v.strip() for k, v in value.items())
    ):
        return value
    return None


def _model_name() -> str:
    import core.config as config

    return config.SMALL_LLM


def _translate(
    language: str, bullets: List[str], glossary: Dict[str, str]
) -> Tuple[List[str], Dict[str, str]]:
    """One SMALL_LLM call for bullets + glossary. Raises on any unusable output."""
    source = {
        "bullets": bullets,
        "glossary": [{"term": term, "definition": definition} for term, definition in glossary.items()],
    }
    messages = baseline_primer_translation_messages(
        language=language,
        source_json=json.dumps(source, ensure_ascii=False, indent=2),
    )
    response = bind_json_schema(_get_model(), BaselinePrimerTranslation).invoke(messages)
    # parse_structured raises on a refusal or empty text (DEE-72).
    result = parse_structured(response, BaselinePrimerTranslation)

    translated_bullets = [bullet.strip() for bullet in result.bullets]
    if len(translated_bullets) != len(bullets) or not all(translated_bullets):
        raise ValueError(
            f"bullet count mismatch: expected {len(bullets)}, got {len(result.bullets)}"
        )
    if len(result.glossary) != len(glossary):
        raise ValueError(
            f"glossary count mismatch: expected {len(glossary)}, got {len(result.glossary)}"
        )

    translated_glossary: Dict[str, str] = {}
    for original_term, entry in zip(glossary.keys(), result.glossary):
        definition = entry.definition.strip()
        if not definition:
            raise ValueError("empty glossary definition")
        term = entry.term.strip() or original_term
        if term in translated_glossary:
            # Two terms collapsed into one after translation: keep the source term.
            term = original_term
        translated_glossary[term] = definition
    if len(translated_glossary) != len(glossary):
        # Still colliding: fall back to the English terms as keys, in order.
        translated_glossary = {
            original_term: entry.definition.strip()
            for original_term, entry in zip(glossary.keys(), result.glossary)
        }
    return translated_bullets, translated_glossary


def _upsert(db: Session, *, lesson_id: int, language: str, rows: Dict[str, Tuple[str, str]]) -> None:
    """rows: {field: (translated_text, source_hash)}. Idempotent; safe under races."""
    now = datetime.now(timezone.utc)
    model_name = _model_name()
    for field, (translated_text, source_hash) in rows.items():
        stmt = pg_insert(LessonTranslation).values(
            entity_type=ENTITY_TYPE,
            entity_id=lesson_id,
            field=field,
            language=language,
            translated_text=translated_text,
            source="mt",
            translated_at=now,
            model=model_name,
            source_hash=source_hash,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["entity_type", "entity_id", "field", "language"],
            set_={
                "translated_text": stmt.excluded.translated_text,
                "source": stmt.excluded.source,
                "translated_at": stmt.excluded.translated_at,
                "model": stmt.excluded.model,
                "source_hash": stmt.excluded.source_hash,
                "reviewed_at": None,
            },
        )
        db.execute(stmt)
    db.commit()


def get_localized_baseline_primer(
    db: Session,
    *,
    lesson_id: int,
    bullets: Optional[List[str]],
    glossary: Optional[Dict[str, str]],
    language: str,
) -> Tuple[List[str], Dict[str, str]]:
    """Return (bullets, glossary) in `language`.

    English (or empty source) returns the inputs untouched with zero DB/LLM
    calls. Otherwise: cache hit -> stored translation; miss/stale -> translate,
    store, return. Any failure -> the English inputs. Never raises.

    Sync on purpose: called from the plain-`def` baseline route, which FastAPI
    runs in the threadpool. The pooled connection is released before the LLM
    call so a slow translation never pins the small sync pool.
    """
    english_bullets = list(bullets or [])
    english_glossary = dict(glossary or {})
    if is_default_language(language) or (not english_bullets and not english_glossary):
        return english_bullets, english_glossary

    try:
        wanted: Dict[str, str] = {}  # field -> source_hash
        if english_bullets:
            wanted[BULLETS_FIELD] = source_text_hash(_canonical_json(english_bullets))
        if english_glossary:
            wanted[GLOSSARY_FIELD] = source_text_hash(_canonical_json(english_glossary))

        cached_rows = (
            db.query(LessonTranslation)
            .filter(
                LessonTranslation.entity_type == ENTITY_TYPE,
                LessonTranslation.entity_id == lesson_id,
                LessonTranslation.language == language,
                LessonTranslation.field.in_(list(wanted)),
            )
            .all()
        )
        cached = {row.field: row for row in cached_rows if row.source_hash == wanted.get(row.field)}

        hit_bullets = (
            _decode_bullets(cached[BULLETS_FIELD].translated_text, len(english_bullets))
            if BULLETS_FIELD in cached
            else None
        )
        hit_glossary = (
            _decode_glossary(cached[GLOSSARY_FIELD].translated_text, len(english_glossary))
            if GLOSSARY_FIELD in cached
            else None
        )
        bullets_ok = not english_bullets or hit_bullets is not None
        glossary_ok = not english_glossary or hit_glossary is not None
        if bullets_ok and glossary_ok:
            return (hit_bullets or []), (hit_glossary or {})
    except Exception:
        logger.error(
            "Baseline primer translation cache read failed; serving English",
            exc_info=True,
            extra={"lesson_id": lesson_id, "language": language},
        )
        _safe_rollback(db)
        return english_bullets, english_glossary

    # Miss or stale. Release the pooled connection before the LLM call.
    try:
        db.close()
    except Exception:
        pass

    try:
        translated_bullets, translated_glossary = _translate(
            language, english_bullets, english_glossary
        )
    except Exception:
        logger.warning(
            "Baseline primer translation failed; serving English",
            exc_info=True,
            extra={"lesson_id": lesson_id, "language": language},
        )
        return english_bullets, english_glossary

    rows: Dict[str, Tuple[str, str]] = {}
    if english_bullets:
        rows[BULLETS_FIELD] = (_canonical_json(translated_bullets), wanted[BULLETS_FIELD])
    if english_glossary:
        rows[GLOSSARY_FIELD] = (_canonical_json(translated_glossary), wanted[GLOSSARY_FIELD])
    try:
        _upsert(db, lesson_id=lesson_id, language=language, rows=rows)
    except Exception:
        # The translation is still good; it just isn't cached this time.
        logger.error(
            "Baseline primer translation cache write failed",
            exc_info=True,
            extra={"lesson_id": lesson_id, "language": language},
        )
        _safe_rollback(db)

    return translated_bullets, translated_glossary


def _safe_rollback(db: Session) -> None:
    try:
        db.rollback()
    except Exception:
        pass
