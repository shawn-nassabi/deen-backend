"""DEE-63: lesson primers and Ask Deen (hikmah elaborate) answer in the app language.

Mock-based, no network: covers language validation (422), pass-through from each
endpoint, byte-identical English prompts, the baseline-primer translation cache
(hit / miss / stale / fallback to English) and the language-keyed personalized
primer cache.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from pydantic import ValidationError

# core.auth fetches the JWKS over the network at import time; keep it offline.
with patch("requests.get") as _jwks_get:
    _jwks_get.return_value.json.return_value = {"keys": []}
    from core.auth import auth  # noqa: E402

import api.hikmah as hikmah_api  # noqa: E402
import api.primers as primers_api  # noqa: E402
import services.primer_service as primer_service_module  # noqa: E402
import services.primer_translation_service as pts  # noqa: E402
from core import prompt_templates as pt  # noqa: E402
from core.languages import (  # noqa: E402
    APP_LANGUAGES,
    TRANSLATION_LANGUAGES,
    normalize_app_language,
)
from core.utils import source_text_hash  # noqa: E402
from db.crud.lessons import lesson_crud  # noqa: E402
from db.session import get_db  # noqa: E402
from models.JWTBearer import JWTAuthorizationCredentials  # noqa: E402
from models.schemas import ElaborationRequest, PersonalizedPrimerRequest  # noqa: E402
from services.primer_service import PrimerService  # noqa: E402


EN_BULLETS = ["First English bullet.", "Second English bullet."]
EN_GLOSSARY = {"Tawhid": "The oneness of God.", "Kalam": "Islamic scholastic theology."}
AR_BULLETS = ["النقطة الأولى.", "النقطة الثانية."]
AR_GLOSSARY = {"Tawhid": "وحدانية الله.", "Kalam": "علم الكلام."}


def _canon(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# Language list + validation
# --------------------------------------------------------------------------- #

class TestLanguageValidation:
    def test_app_languages_are_english_plus_translation_languages(self):
        assert APP_LANGUAGES == ("english",) + TRANSLATION_LANGUAGES
        assert "bahasa melayu" in APP_LANGUAGES

    def test_translate_lessons_script_reuses_canonical_list(self):
        from scripts import translate_lessons

        assert translate_lessons.SUPPORTED_LANGUAGES == list(TRANSLATION_LANGUAGES)

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("arabic", "arabic"),
            ("Arabic", "arabic"),
            ("  FARSI ", "farsi"),
            ("Bahasa Melayu", "bahasa melayu"),
            ("bahasa  melayu", "bahasa melayu"),
            ("English", "english"),
            (None, "english"),
            ("", "english"),
        ],
    )
    def test_normalize_accepts_case_insensitive(self, raw, expected):
        assert normalize_app_language(raw) == expected

    @pytest.mark.parametrize("raw", ["klingon", "ar", "en", "spanish", 5])
    def test_normalize_rejects_unknown(self, raw):
        with pytest.raises(ValueError):
            normalize_app_language(raw)

    def test_request_models_default_and_normalize(self):
        base = dict(
            selected_text="s", context_text="c", hikmah_tree_name="t",
            lesson_name="l", lesson_summary="m",
        )
        assert ElaborationRequest(**base).language == "english"
        assert ElaborationRequest(**base, language="URDU").language == "urdu"
        assert PersonalizedPrimerRequest(user_id="u", lesson_id=1).language == "english"
        assert PersonalizedPrimerRequest(user_id="u", lesson_id=1, language="French").language == "french"
        with pytest.raises(ValidationError):
            ElaborationRequest(**base, language="klingon")
        with pytest.raises(ValidationError):
            PersonalizedPrimerRequest(user_id="u", lesson_id=1, language="klingon")


# --------------------------------------------------------------------------- #
# Prompts: English keeps the exact bytes; other languages only touch the human message
# --------------------------------------------------------------------------- #

PRIMER_INPUTS = dict(
    lesson_title="T", lesson_content="C", baseline_bullets="• b",
    user_learning_notes="ln", user_interest_notes="in",
    user_knowledge_notes="kn", user_preference_notes="pn",
)
ELAB_INPUTS = dict(
    selected_text="Tawhid", context_text="ctx", hikmah_tree_name="tree",
    lesson_name="lesson", lesson_summary="sum", references="refs",
)


class TestPrompts:
    def test_primer_english_prompt_is_unchanged(self):
        expected_human = pt.primerGenerationUserTemplate.format(**PRIMER_INPUTS)
        for msgs in (
            pt.primer_generation_messages(**PRIMER_INPUTS),
            pt.primer_generation_messages(**PRIMER_INPUTS, language="english"),
        ):
            assert msgs[0].content[0]["text"] == pt.primerGenerationSystemTemplate
            assert msgs[0].content[0]["cache_control"] == {"type": "ephemeral"}
            assert isinstance(msgs[1], HumanMessage)
            assert msgs[1].content == expected_human

    def test_primer_arabic_only_changes_human_message(self):
        en = pt.primer_generation_messages(**PRIMER_INPUTS)
        ar = pt.primer_generation_messages(**PRIMER_INPUTS, language="arabic")
        # Cached system prefix is byte-identical across languages.
        assert ar[0].content == en[0].content
        assert ar[1].content.startswith(en[1].content)
        tail = ar[1].content[len(en[1].content):]
        assert "Arabic" in tail and "personalized_bullets" in tail

    def test_elaboration_english_prompt_is_unchanged(self):
        expected_system = pt.hikmahElaborationSystemTemplate.format(
            hikmah_tree_name="tree", lesson_name="lesson", lesson_summary="sum",
            context_text="ctx", references="refs",
        )
        expected_human = pt.hikmahElaborationUserTemplate.format(selected_text="Tawhid")
        for msgs in (
            pt.hikmah_elaboration_messages(**ELAB_INPUTS),
            pt.hikmah_elaboration_messages(**ELAB_INPUTS, language="english"),
        ):
            assert isinstance(msgs[0], SystemMessage)
            assert msgs[0].content == expected_system
            assert msgs[1].content == expected_human

    def test_elaboration_farsi_instruction_in_human_message(self):
        en = pt.hikmah_elaboration_messages(**ELAB_INPUTS)
        fa = pt.hikmah_elaboration_messages(**ELAB_INPUTS, language="farsi")
        assert fa[0].content == en[0].content
        assert fa[1].content.startswith(en[1].content)
        tail = fa[1].content[len(en[1].content):]
        assert "Farsi" in tail
        assert "original Arabic" in tail  # verses/hadith keep the Arabic
        assert "transliterated" in tail

    def test_stream_generator_passes_language_to_prompt(self):
        from modules.generation import stream_generator as sg

        msgs = sg._build_elaboration_messages("Tawhid", "ctx", "tree", "lesson", "sum", [], language="german")
        assert "German" in msgs[1].content
        en = sg._build_elaboration_messages("Tawhid", "ctx", "tree", "lesson", "sum", [])
        assert en[1].content == pt.hikmahElaborationUserTemplate.format(selected_text="Tawhid")

    def test_memory_agent_keeps_notes_in_english(self):
        from agents.core.universal_memory_agent import UniversalMemoryAgent

        prompt = UniversalMemoryAgent._create_universal_prompt(MagicMock())
        system_text = prompt.messages[0].prompt.template
        assert "Always write" in system_text and "in English" in system_text


# --------------------------------------------------------------------------- #
# Endpoints: pass-through and 422
# --------------------------------------------------------------------------- #

def _lesson(**overrides):
    values = dict(
        id=31,
        title="Lesson",
        summary="Summary",
        tags=[],
        baseline_primer_bullets=list(EN_BULLETS),
        baseline_primer_glossary=dict(EN_GLOSSARY),
        baseline_primer_updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture
def app():
    application = FastAPI()
    application.include_router(primers_api.primers_router)
    application.include_router(hikmah_api.hikmah_router)
    fake_db = MagicMock()
    application.dependency_overrides[get_db] = lambda: fake_db
    application.dependency_overrides[auth] = lambda: JWTAuthorizationCredentials(
        jwt_token="t", header={}, claims={"sub": "u1"}, signature="s", message="m"
    )
    with patch.object(lesson_crud, "get", side_effect=lambda db, lesson_id: _lesson(id=lesson_id)), \
         patch.object(primers_api, "SessionLocal", MagicMock()), \
         patch.object(primer_service_module, "EmbeddingService", MagicMock()):
        yield application


async def _request(app: FastAPI, method: str, url: str, **kwargs) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, url, **kwargs)


class TestBaselineEndpoint:
    @pytest.mark.asyncio
    async def test_english_or_omitted_skips_translation(self, app):
        with patch.object(primers_api, "get_localized_baseline_primer") as localize:
            for params in ({}, {"language": "english"}, {"language": "ENGLISH"}):
                r = await _request(app, "GET", "/primers/31/baseline", params=params)
                assert r.status_code == 200
                body = r.json()
                assert body["baseline_bullets"] == EN_BULLETS
                assert body["glossary"] == EN_GLOSSARY
                assert body["lesson_id"] == 31
            localize.assert_not_called()

    @pytest.mark.asyncio
    async def test_language_passed_through_case_insensitive(self, app):
        with patch.object(
            primers_api, "get_localized_baseline_primer", return_value=(AR_BULLETS, AR_GLOSSARY)
        ) as localize:
            r = await _request(app, "GET", "/primers/31/baseline", params={"language": "Arabic"})
        assert r.status_code == 200
        assert r.json()["baseline_bullets"] == AR_BULLETS
        assert r.json()["glossary"] == AR_GLOSSARY
        kwargs = localize.call_args.kwargs
        assert kwargs["language"] == "arabic"
        assert kwargs["lesson_id"] == 31
        assert kwargs["bullets"] == EN_BULLETS

    @pytest.mark.asyncio
    async def test_invalid_language_is_422(self, app):
        r = await _request(app, "GET", "/primers/31/baseline", params={"language": "klingon"})
        assert r.status_code == 422


class TestPersonalizedEndpoints:
    BODY = {"user_id": "u1", "lesson_id": 31}

    @pytest.mark.asyncio
    async def test_personalized_passes_language(self, app):
        result = {"personalized_bullets": ["a", "b"], "generated_at": None, "from_cache": False,
                  "stale": False, "personalized_available": True}
        with patch.object(PrimerService, "generate_personalized_primer",
                          AsyncMock(return_value=result)) as gen:
            r = await _request(app, "POST", "/primers/personalized", json={**self.BODY, "language": "URDU"})
            assert r.status_code == 200
            assert gen.await_args.kwargs["language"] == "urdu"

            r = await _request(app, "POST", "/primers/personalized", json=self.BODY)
            assert r.status_code == 200
            assert gen.await_args.kwargs["language"] == "english"

    @pytest.mark.asyncio
    async def test_personalized_invalid_language_is_422(self, app):
        r = await _request(app, "POST", "/primers/personalized", json={**self.BODY, "language": "xx"})
        assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_stream_passes_language_and_keeps_sse_format(self, app):
        seen: Dict[str, Any] = {}

        async def fake_stream(self, **kwargs):
            seen.update(kwargs)
            yield {"type": "bullet", "index": 0, "content": "مرحبا"}

        with patch.object(PrimerService, "stream_personalized_primer", fake_stream):
            r = await _request(app, "POST", "/primers/personalized/stream",
                               json={**self.BODY, "language": "Bahasa Melayu"})
        assert r.status_code == 200
        assert seen["language"] == "bahasa melayu"
        assert "event: bullet\ndata: " in r.text
        assert "event: done" in r.text

    @pytest.mark.asyncio
    async def test_stream_invalid_language_is_422(self, app):
        r = await _request(app, "POST", "/primers/personalized/stream",
                           json={**self.BODY, "language": "klingon"})
        assert r.status_code == 422


class TestElaborateEndpoint:
    BODY = dict(selected_text="Tawhid", context_text="ctx", hikmah_tree_name="tree",
                lesson_name="lesson", lesson_summary="sum")

    @pytest.mark.asyncio
    async def test_language_passed_to_pipeline(self, app):
        async def gen():
            yield "ok"

        pipeline_mock = AsyncMock(side_effect=lambda **kw: StreamingResponse(gen(), media_type="text/event-stream"))
        with patch.object(hikmah_api.pipeline, "hikmah_elaboration_pipeline_streaming", pipeline_mock):
            r = await _request(app, "POST", "/hikmah/elaborate/stream", json={**self.BODY, "language": "French"})
            assert r.status_code == 200
            assert pipeline_mock.await_args.kwargs["language"] == "french"

            r = await _request(app, "POST", "/hikmah/elaborate/stream", json=self.BODY)
            assert r.status_code == 200
            assert pipeline_mock.await_args.kwargs["language"] == "english"

    @pytest.mark.asyncio
    async def test_invalid_language_is_422(self, app):
        r = await _request(app, "POST", "/hikmah/elaborate/stream", json={**self.BODY, "language": "klingon"})
        assert r.status_code == 422

    @pytest.mark.asyncio
    async def test_pipeline_threads_language_to_generator(self):
        from core import pipeline

        captured: Dict[str, Any] = {}

        def fake_stream(*args, **kwargs):
            captured.update(kwargs)

            async def g():
                yield "x"
            return g()

        with patch.object(pipeline.retriever, "aretrieve_shia_documents", AsyncMock(return_value=[])), \
             patch.object(pipeline.stream_generator, "agenerate_elaboration_response_stream", fake_stream):
            await pipeline.hikmah_elaboration_pipeline_streaming("s", "c", "t", "l", "m", user_id=None, language="urdu")
        assert captured["language"] == "urdu"


# --------------------------------------------------------------------------- #
# Baseline primer translation cache
# --------------------------------------------------------------------------- #

def _row(field: str, text: str, source_hash: str):
    return SimpleNamespace(field=field, translated_text=text, source_hash=source_hash)


def _db_with_rows(rows: List[Any]) -> MagicMock:
    db = MagicMock()
    db.query.return_value.filter.return_value.all.return_value = rows
    return db


class _FakeStructured:
    def __init__(self, response=None, exc: Optional[Exception] = None, on_invoke=None):
        self.response = response
        self.exc = exc
        self.on_invoke = on_invoke
        self.calls: List[Any] = []

    def invoke(self, messages):
        self.calls.append(messages)
        if self.on_invoke:
            self.on_invoke()
        if self.exc:
            raise self.exc
        return self.response


def _translation_response(bullets=AR_BULLETS, glossary=AR_GLOSSARY, **meta) -> AIMessage:
    payload = {"bullets": bullets, "glossary": [{"term": k, "definition": v} for k, v in glossary.items()]}
    return AIMessage(content=json.dumps(payload, ensure_ascii=False), response_metadata=meta)


def _localize(db, language="arabic"):
    return pts.get_localized_baseline_primer(
        db, lesson_id=31, bullets=EN_BULLETS, glossary=EN_GLOSSARY, language=language
    )


class TestBaselineTranslationService:
    def test_english_is_a_noop(self):
        db = MagicMock()
        with patch.object(pts, "bind_json_schema") as bind:
            assert _localize(db, "english") == (EN_BULLETS, EN_GLOSSARY)
        db.query.assert_not_called()
        bind.assert_not_called()

    def test_cache_hit_skips_llm(self):
        rows = [
            _row(pts.BULLETS_FIELD, _canon(AR_BULLETS), source_text_hash(_canon(EN_BULLETS))),
            _row(pts.GLOSSARY_FIELD, _canon(AR_GLOSSARY), source_text_hash(_canon(EN_GLOSSARY))),
        ]
        db = _db_with_rows(rows)
        with patch.object(pts, "bind_json_schema") as bind:
            assert _localize(db) == (AR_BULLETS, AR_GLOSSARY)
        bind.assert_not_called()
        db.execute.assert_not_called()

    def test_cache_miss_translates_stores_and_releases_connection_first(self):
        db = _db_with_rows([])
        closed_before_llm = {}
        fake = _FakeStructured(
            _translation_response(),
            on_invoke=lambda: closed_before_llm.setdefault("v", db.close.called),
        )
        with patch.object(pts, "_get_model", return_value=MagicMock()), \
             patch.object(pts, "bind_json_schema", return_value=fake), \
             patch.object(pts, "_upsert") as upsert:
            assert _localize(db) == (AR_BULLETS, AR_GLOSSARY)
        assert closed_before_llm["v"] is True
        assert len(fake.calls) == 1
        human = fake.calls[0][1].content
        assert "Arabic" in human and EN_BULLETS[0] in human
        rows = upsert.call_args.kwargs["rows"]
        assert upsert.call_args.kwargs["language"] == "arabic"
        assert rows[pts.BULLETS_FIELD] == (_canon(AR_BULLETS), source_text_hash(_canon(EN_BULLETS)))
        assert rows[pts.GLOSSARY_FIELD] == (_canon(AR_GLOSSARY), source_text_hash(_canon(EN_GLOSSARY)))

    def test_stale_hash_is_a_miss(self):
        rows = [
            _row(pts.BULLETS_FIELD, _canon(["old"] * 2), "stale-hash"),
            _row(pts.GLOSSARY_FIELD, _canon(AR_GLOSSARY), source_text_hash(_canon(EN_GLOSSARY))),
        ]
        db = _db_with_rows(rows)
        fake = _FakeStructured(_translation_response())
        with patch.object(pts, "_get_model", return_value=MagicMock()), \
             patch.object(pts, "bind_json_schema", return_value=fake), \
             patch.object(pts, "_upsert"):
            assert _localize(db) == (AR_BULLETS, AR_GLOSSARY)
        assert len(fake.calls) == 1

    def test_upsert_executes_and_commits(self):
        db = _db_with_rows([])
        fake = _FakeStructured(_translation_response())
        with patch.object(pts, "_get_model", return_value=MagicMock()), \
             patch.object(pts, "bind_json_schema", return_value=fake):
            _localize(db)
        assert db.execute.call_count == 2  # one upsert per field
        db.commit.assert_called_once()

    @pytest.mark.parametrize(
        "fake",
        [
            _FakeStructured(exc=RuntimeError("anthropic down")),
            _FakeStructured(_translation_response(stop_reason="refusal")),
            _FakeStructured(AIMessage(content="")),
            _FakeStructured(AIMessage(content="not json")),
            _FakeStructured(_translation_response(bullets=["only one"])),
            _FakeStructured(_translation_response(glossary={"Tawhid": "x"})),
        ],
        ids=["llm-error", "refusal", "empty", "bad-json", "bullet-count", "glossary-count"],
    )
    def test_translation_failure_falls_back_to_english(self, fake):
        db = _db_with_rows([])
        with patch.object(pts, "_get_model", return_value=MagicMock()), \
             patch.object(pts, "bind_json_schema", return_value=fake), \
             patch.object(pts, "_upsert") as upsert:
            assert _localize(db) == (EN_BULLETS, EN_GLOSSARY)
        upsert.assert_not_called()

    def test_db_read_failure_falls_back_to_english(self):
        db = MagicMock()
        db.query.side_effect = RuntimeError("db down")
        with patch.object(pts, "bind_json_schema") as bind:
            assert _localize(db) == (EN_BULLETS, EN_GLOSSARY)
        bind.assert_not_called()

    def test_cache_write_failure_still_returns_translation(self):
        db = _db_with_rows([])
        db.execute.side_effect = RuntimeError("write failed")
        fake = _FakeStructured(_translation_response())
        with patch.object(pts, "_get_model", return_value=MagicMock()), \
             patch.object(pts, "bind_json_schema", return_value=fake):
            assert _localize(db) == (AR_BULLETS, AR_GLOSSARY)
        db.rollback.assert_called()

    @pytest.mark.asyncio
    async def test_endpoint_falls_back_to_english_on_translation_failure(self, app):
        fake = _FakeStructured(exc=RuntimeError("anthropic down"))
        app.dependency_overrides[get_db] = lambda: _db_with_rows([])
        with patch.object(pts, "_get_model", return_value=MagicMock()), \
             patch.object(pts, "bind_json_schema", return_value=fake):
            r = await _request(app, "GET", "/primers/31/baseline", params={"language": "arabic"})
        assert r.status_code == 200
        assert r.json()["baseline_bullets"] == EN_BULLETS
        assert r.json()["glossary"] == EN_GLOSSARY

    def test_audit_skips_baseline_primer_rows(self):
        """scripts/translate_lessons.py --audit must ignore the new fields cleanly."""
        from scripts import translate_lessons as tl

        assert "baseline_primer_bullets" not in tl.ENTITY_FIELD_MAP["lesson"][1]
        row = SimpleNamespace(
            entity_type="lesson", entity_id=31, field=pts.BULLETS_FIELD,
            language="arabic", translated_text=_canon(AR_BULLETS),
        )
        session = MagicMock()
        session.__enter__ = MagicMock(return_value=session)
        session.__exit__ = MagicMock(return_value=False)
        with patch.object(tl, "_load_sources", return_value={("lesson", 31, "title"): "Lesson"}), \
             patch.object(tl, "_load_translations", return_value=[row]):
            findings = tl.audit_translations(
                session_factory=lambda: session, entity_types=["lesson"], languages=["arabic"]
            )
        assert findings == []


# --------------------------------------------------------------------------- #
# Personalized primers: language-keyed cache + generation language
# --------------------------------------------------------------------------- #

class _FakePrimerTable:
    """In-memory stand-in for personalized_primer_crud, keyed like the real PK."""

    def __init__(self):
        self.rows: Dict[tuple, SimpleNamespace] = {}

    def get_by_user_lesson_language(self, db, user_id, lesson_id, language="english"):
        return self.rows.get((user_id, lesson_id, language))

    def create(self, db, obj_in):
        data = obj_in.model_dump()
        self.rows[(data["user_id"], data["lesson_id"], data["language"])] = SimpleNamespace(**data)

    def update(self, db, db_obj, obj_in):
        for k, v in obj_in.model_dump(exclude_unset=True).items():
            if v is not None:
                setattr(db_obj, k, v)
        return db_obj


@pytest.fixture
def primer_env():
    table = _FakePrimerTable()
    db = MagicMock()
    lesson = _lesson()
    calls: List[Dict[str, Any]] = []

    class _LLM:
        def __init__(self, name):
            self.name = name

        async def ainvoke(self, messages):
            human = messages[1].content
            calls.append({"model": self.name, "messages": messages})
            bullets = AR_BULLETS if "OUTPUT LANGUAGE" in human else EN_BULLETS
            return AIMessage(content=json.dumps({"personalized_bullets": bullets}, ensure_ascii=False))

        async def astream(self, messages):
            yield await self.ainvoke(messages)

    signals = {
        "available": True, "learning_notes": [], "interest_notes": [], "knowledge_notes": [],
        "preference_notes": [], "memory_version": datetime.now(timezone.utc) - timedelta(days=1),
        "total_interactions": 3, "similarity_based": False,
    }
    with patch.object(primer_service_module, "personalized_primer_crud", table), \
         patch.object(primer_service_module, "EmbeddingService", MagicMock()), \
         patch.object(primer_service_module, "primers_model", _LLM("english-model")), \
         patch.object(primer_service_module, "_multilingual_primers_model", _LLM("multilingual-model")), \
         patch("db.crud.lessons.lesson_crud.get", return_value=lesson), \
         patch.object(PrimerService, "_fetch_user_signals", return_value=signals), \
         patch.object(PrimerService, "_fetch_lesson_content", return_value=[]), \
         patch.object(PrimerService, "_get_memory_version", return_value=None), \
         patch.object(primer_service_module, "is_primer_fresh", return_value=True):
        yield SimpleNamespace(service=PrimerService(db), table=table, calls=calls)


class TestPersonalizedLanguageCache:
    @pytest.mark.asyncio
    async def test_cache_is_separated_by_language(self, primer_env):
        svc = primer_env.service

        en = await svc.generate_personalized_primer("u1", 31)
        assert en["from_cache"] is False and en["personalized_bullets"] == EN_BULLETS
        assert ("u1", 31, "english") in primer_env.table.rows

        # Arabic request must NOT be served the cached English primer.
        ar = await svc.generate_personalized_primer("u1", 31, language="arabic")
        assert ar["from_cache"] is False and ar["personalized_bullets"] == AR_BULLETS
        assert primer_env.table.rows[("u1", 31, "arabic")].personalized_bullets == AR_BULLETS
        assert primer_env.table.rows[("u1", 31, "english")].personalized_bullets == EN_BULLETS

        # Each language now hits its own cache entry.
        en2 = await svc.generate_personalized_primer("u1", 31)
        ar2 = await svc.generate_personalized_primer("u1", 31, language="arabic")
        assert en2["from_cache"] is True and en2["personalized_bullets"] == EN_BULLETS
        assert ar2["from_cache"] is True and ar2["personalized_bullets"] == AR_BULLETS
        assert len(primer_env.calls) == 2

    @pytest.mark.asyncio
    async def test_models_and_prompts_per_language(self, primer_env):
        svc = primer_env.service
        await svc.generate_personalized_primer("u1", 31, force_refresh=True)
        await svc.generate_personalized_primer("u1", 31, force_refresh=True, language="arabic")
        en_call, ar_call = primer_env.calls
        # English keeps the original model and the exact original prompt.
        assert en_call["model"] == "english-model"
        assert "OUTPUT LANGUAGE" not in en_call["messages"][1].content
        assert ar_call["model"] == "multilingual-model"
        assert "OUTPUT LANGUAGE" in ar_call["messages"][1].content
        assert ar_call["messages"][0].content == en_call["messages"][0].content

    @pytest.mark.asyncio
    async def test_stream_uses_language_keyed_cache(self, primer_env):
        svc = primer_env.service
        primer_env.table.rows[("u1", 31, "english")] = SimpleNamespace(
            personalized_bullets=EN_BULLETS, generated_at=datetime.now(timezone.utc),
        )

        async def collect(language):
            return [e async for e in svc.stream_personalized_primer("u1", 31, language=language)]

        en_events = await collect("english")
        assert [e["content"] for e in en_events if e["type"] == "bullet"] == EN_BULLETS
        assert [e for e in en_events if e["type"] == "metadata"][0]["from_cache"] is True
        assert primer_env.calls == []

        ar_events = await collect("arabic")
        assert [e for e in ar_events if e["type"] == "metadata"][-1]["from_cache"] is False
        assert len(primer_env.calls) == 1
        assert primer_env.table.rows[("u1", 31, "arabic")].personalized_bullets == AR_BULLETS

    def test_crud_lookup_filters_on_language(self):
        from db.crud.personalized_primers import personalized_primer_crud

        db = MagicMock()
        personalized_primer_crud.get_by_user_lesson_language(db, "u1", 31, "farsi")
        stmt = db.execute.call_args.args[0]
        compiled = stmt.compile()
        assert "personalized_primers.language" in str(compiled)
        assert "farsi" in compiled.params.values()
