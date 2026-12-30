"""
Regression tests for the sync-DB-pool deadlock (lesson-open hang, 2026-12-15).

Opening a lesson fires ~6 concurrent requests (baseline primer, personalized
primer SSE stream, hikmah tree, lesson content, lessons list, lesson detail).
All of them hung for 30 s and then failed with
``QueuePool limit of size 2 overflow 1 reached, connection timed out``.

Root cause: ``async def`` primer handlers (and PrimerService's async methods)
ran synchronous SQLAlchemy queries directly on the event loop. When the tiny
sync pool was already held by the plain ``def`` routes (running in the
threadpool), the on-loop pool checkout blocked the WHOLE event loop for
``pool_timeout``. The ``def`` routes had already finished their queries, but
handing their result back and running their ``get_db`` teardown (which is what
returns the connection) both need the event loop -> nothing could be released
until the 30 s timeout fired.

These tests use a fake, bounded, blocking connection pool (no real DB / LLM):

* every sync DB touch must happen OFF the event-loop thread;
* the concurrent lesson-open burst must complete well inside the pool timeout;
* the SSE stream must return its connection when it finishes.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessageChunk

# core.auth fetches the Supabase JWKS over the network at import time; give it
# an empty key set so importing the primers router stays offline.
with patch("requests.get") as _jwks_get:
    _jwks_get.return_value.json.return_value = {"keys": []}
    from core.auth import auth  # noqa: E402

import api.primers as primers_api  # noqa: E402
import db.routers.lessons as lessons_router  # noqa: E402
import services.primer_service as primer_service_module  # noqa: E402
from db.crud.lessons import lesson_crud  # noqa: E402
from db.session import get_db  # noqa: E402
from models.JWTBearer import JWTAuthorizationCredentials  # noqa: E402
from services.primer_service import PrimerService  # noqa: E402


POOL_TIMEOUT_S = 3.0


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


class FakePool:
    """Bounded blocking pool mimicking QueuePool checkout semantics."""

    def __init__(self, size: int, timeout: float) -> None:
        self._sem = threading.BoundedSemaphore(size)
        self.size = size
        self.timeout = timeout
        self.in_use = 0
        self.on_loop_checkouts: List[str] = []
        self._lock = threading.Lock()

    def checkout(self, who: str) -> None:
        if _on_event_loop():
            self.on_loop_checkouts.append(who)
        if not self._sem.acquire(timeout=self.timeout):
            raise TimeoutError(f"fake pool exhausted ({who})")
        with self._lock:
            self.in_use += 1

    def checkin(self) -> None:
        with self._lock:
            self.in_use -= 1
        self._sem.release()


class FakeSession:
    """Lazily checks out on first use, like a SQLAlchemy Session."""

    def __init__(self, pool: FakePool) -> None:
        self.pool = pool
        self.holding = False
        self.closed_count = 0

    def use(self, who: str) -> None:
        if _on_event_loop():
            # Record even if the connection is already held: any sync DB
            # round trip on the loop thread blocks every other request.
            self.pool.on_loop_checkouts.append(f"{who} (query)")
        if not self.holding:
            self.pool.checkout(who)
            self.holding = True

    def close(self) -> None:
        self.closed_count += 1
        if self.holding:
            self.holding = False
            self.pool.checkin()


def _fake_lesson(lesson_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=lesson_id,
        title="Lesson",
        summary="Summary",
        tags=["tag"],
        baseline_primer_bullets=["b1", "b2"],
        baseline_primer_glossary={},
        baseline_primer_updated_at=None,
        updated_at=None,
        # LessonRead fields
        slug="lesson",
        hikmah_tree_id=7,
        language_code="en",
        author_id=None,
        estimated_minutes=None,
        published_at=None,
        order_position=1,
        status="published",
        created_at=None,
    )


class _FakeLLM:
    async def astream(self, messages: Any):
        payload = json.dumps({"personalized_bullets": ["first bullet", "second bullet"]})
        for i in range(0, len(payload), 8):
            await asyncio.sleep(0.01)
            yield AIMessageChunk(content=payload[i : i + 8])


@pytest.fixture
def harness():
    pool = FakePool(size=2, timeout=POOL_TIMEOUT_S)
    sessions: List[FakeSession] = []

    def new_session() -> FakeSession:
        s = FakeSession(pool)
        sessions.append(s)
        return s

    def fake_get_db():
        s = new_session()
        try:
            yield s
        finally:
            s.close()

    def fake_lesson_get(db: FakeSession, lesson_id: int):
        db.use("lesson_crud.get")
        time.sleep(0.05)  # network round trip
        return _fake_lesson(lesson_id)

    def fake_apply_translations(db: FakeSession, *args: Any, **kwargs: Any) -> None:
        db.use("apply_translations")
        time.sleep(0.3)  # sync route keeps its connection for a while

    def fake_cached(self: PrimerService, user_id: str, lesson_id: int, language: str = "english") -> Optional[dict]:
        self.db.use("_get_cached_primer")
        return None

    def fake_signals(self: PrimerService, **kwargs: Any) -> dict:
        self.db.use("_fetch_user_signals")
        return {
            "available": True,
            "learning_notes": [],
            "interest_notes": [],
            "knowledge_notes": [],
            "preference_notes": [],
            "similarity_based": False,
        }

    def fake_content(self: PrimerService, lesson_id: int) -> list:
        self.db.use("_fetch_lesson_content")
        return []

    def fake_cache(self: PrimerService, **kwargs: Any) -> None:
        self.db.use("_cache_primer")

    app = FastAPI()
    app.include_router(primers_api.primers_router)
    app.include_router(lessons_router.router)
    app.dependency_overrides[get_db] = fake_get_db
    app.dependency_overrides[auth] = lambda: JWTAuthorizationCredentials(
        jwt_token="t", header={}, claims={"sub": "u1"}, signature="s", message="m"
    )

    with patch.object(lesson_crud, "get", side_effect=fake_lesson_get), \
         patch.object(lessons_router.lesson_translation_service, "apply_translations",
                      side_effect=fake_apply_translations), \
         patch.object(primers_api, "SessionLocal", side_effect=new_session, create=True), \
         patch.object(primer_service_module, "EmbeddingService", MagicMock()), \
         patch.object(primer_service_module, "primers_model", _FakeLLM()), \
         patch.object(PrimerService, "_get_cached_primer", fake_cached), \
         patch.object(PrimerService, "_fetch_user_signals", fake_signals), \
         patch.object(PrimerService, "_fetch_lesson_content", fake_content), \
         patch.object(PrimerService, "_cache_primer", fake_cache):
        yield SimpleNamespace(app=app, pool=pool, sessions=sessions)


async def _lesson_open_burst(app: FastAPI):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=30) as c:
        stream_body = {"user_id": "u1", "lesson_id": 31, "force_refresh": False, "filter": False}
        return await asyncio.gather(
            c.get("/lessons/31"),
            c.get("/lessons/31", params={"language": "urdu"}),
            c.get("/lessons/31", params={"language": "arabic"}),
            c.get("/primers/31/baseline"),
            c.post("/primers/personalized/stream", json=stream_body),
            c.post("/primers/personalized", json=stream_body),
        )


@pytest.mark.asyncio
async def test_lesson_open_burst_never_touches_sync_db_on_event_loop(harness):
    """Every sync DB call must run in the threadpool, never on the loop thread."""
    responses = await _lesson_open_burst(harness.app)

    assert [r.status_code for r in responses] == [200] * len(responses)
    assert harness.pool.on_loop_checkouts == [], (
        "sync DB access on the event loop thread: " f"{harness.pool.on_loop_checkouts}"
    )


@pytest.mark.asyncio
async def test_lesson_open_burst_completes_without_pool_timeout(harness):
    """The concurrent burst must not stall until pool_timeout (the 30 s hang)."""
    start = time.perf_counter()
    responses = await _lesson_open_burst(harness.app)
    elapsed = time.perf_counter() - start

    assert [r.status_code for r in responses] == [200] * len(responses)
    assert elapsed < POOL_TIMEOUT_S, f"burst took {elapsed:.2f}s (pool timeout {POOL_TIMEOUT_S}s)"

    stream_text = responses[4].text
    assert "event: done" in stream_text and '"success": true' in stream_text
    assert "event: bullet" in stream_text
    assert "Internal server error" not in stream_text


@pytest.mark.asyncio
async def test_stream_returns_its_connection(harness):
    """The SSE stream owns a short-lived session and closes it when done."""
    transport = httpx.ASGITransport(app=harness.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post(
            "/primers/personalized/stream",
            json={"user_id": "u1", "lesson_id": 31, "force_refresh": False, "filter": False},
        )

    assert r.status_code == 200
    assert '"success": true' in r.text
    assert harness.pool.in_use == 0
    assert harness.sessions and all(not s.holding for s in harness.sessions)
    assert all(s.closed_count >= 1 for s in harness.sessions)
