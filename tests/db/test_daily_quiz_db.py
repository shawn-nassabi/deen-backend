"""Daily quiz against a real Postgres: migration, seeding, concurrency, end to end.

Runs only when DAILY_QUIZ_TEST_DATABASE_URL names a throwaway database on this
machine. It never falls back to the app's DB_* settings and refuses any other
host, because it drops and recreates the daily quiz tables:

    DAILY_QUIZ_TEST_DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/quiz_test \
        pytest tests/db/test_daily_quiz_db.py -q

The database must be empty, or hold only what an earlier run left behind. The
other tables' migrations are skipped (they need pgvector) by stamping the
revision before this one.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Iterator, List
from unittest.mock import patch

import httpx
import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from fastapi import Request
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

URL_ENV = "DAILY_QUIZ_TEST_DATABASE_URL"
if not os.getenv(URL_ENV):
    pytest.skip(f"{URL_ENV} is not set", allow_module_level=True)


def local_database_url(raw: str) -> URL:
    """The URL without its driver, or ValueError unless it is plainly on this machine."""
    url = make_url(raw)
    # libpq lets query parameters such as ?host= override the host.
    if url.host not in ("localhost", "127.0.0.1", "::1") or url.query or not url.database:
        raise ValueError(f"{URL_ENV} must name a database on localhost, without query parameters")
    return url


DATABASE = local_database_url(os.environ[URL_ENV])

# core.auth fetches the Supabase JWKS over the network at import time.
with patch("requests.get") as _jwks_get:
    _jwks_get.return_value.json.return_value = {"keys": []}
    import main  # noqa: E402
    from core.auth import auth  # noqa: E402

from db.async_session import get_db_async  # noqa: E402
from db.models.daily_quiz import DailyQuizQuestion  # noqa: E402
from db.repositories.daily_quiz_repository import DailyQuizRepository  # noqa: E402
from models.JWTBearer import JWTAuthorizationCredentials  # noqa: E402
from scripts import seed_daily_quiz as seed  # noqa: E402
from services.account_service import delete_user_data  # noqa: E402
from services.daily_quiz_service import utc_now  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PREVIOUS_REVISION = "primers_language_001"
TABLES = {"daily_quiz_questions", "daily_quiz_schedule", "daily_quiz_translations", "daily_quiz_answers"}
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
TODAY = NOW.date()
ALICE, BOB = "alice-sub-uuid", "bob-sub-uuid"
CONCURRENT = 8


def _day(offset: int) -> date:
    return TODAY + timedelta(days=offset)


# --------------------------------------------------------------------------- #
# Database
# --------------------------------------------------------------------------- #

def _alembic(*args: str) -> None:
    """Run alembic with every DB_* setting taken from the test URL."""
    env = {
        **os.environ,
        "DB_USER": DATABASE.username or "",
        "DB_PASSWORD": DATABASE.password or "",
        "DB_HOST": DATABASE.host or "",
        "DB_PORT": str(DATABASE.port or 5432),
        "DB_NAME": DATABASE.database or "",
    }
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=PROJECT_ROOT, env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def _tables(engine: Engine) -> set:
    return set(inspect(engine).get_table_names())


def _drop_everything(engine: Engine) -> None:
    with engine.begin() as conn:
        for table in (*sorted(TABLES), "alembic_version"):
            conn.execute(text(f"DROP TABLE IF EXISTS {table} CASCADE"))


@pytest.fixture(scope="module")
def migrated() -> Iterator[Engine]:
    engine = create_engine(DATABASE.set(drivername="postgresql+psycopg2"), poolclass=NullPool)
    others = _tables(engine) - TABLES - {"alembic_version"}
    if others:
        pytest.fail(f"{DATABASE.database} is not a throwaway database; it has {sorted(others)}")
    _drop_everything(engine)
    _alembic("stamp", PREVIOUS_REVISION)
    _alembic("upgrade", "head")
    yield engine
    _drop_everything(engine)


@pytest.fixture
def engine(migrated: Engine) -> Engine:
    """The migrated database with every daily quiz table empty."""
    with migrated.begin() as conn:
        conn.execute(text(f"TRUNCATE {', '.join(sorted(TABLES))} RESTART IDENTITY CASCADE"))
    return migrated


def _rows(engine: Engine, table: str) -> List[Dict[str, Any]]:
    with engine.connect() as conn:
        return [dict(row) for row in conn.execute(text(f"SELECT * FROM {table} ORDER BY 1, 2")).mappings()]


def _snapshot(engine: Engine) -> Dict[str, List[Dict[str, Any]]]:
    return {table: _rows(engine, table) for table in TABLES}


def _schedule(engine: Engine) -> Dict[date, int]:
    return {row["quiz_date"]: row["question_id"] for row in _rows(engine, "daily_quiz_schedule")}


# --------------------------------------------------------------------------- #
# Seeding
# --------------------------------------------------------------------------- #

class Seeder:
    """The seed script's `main`, on the test database, with content of our own."""

    def __init__(self, content_dir: Path):
        self.content_dir = content_dir
        self.questions = [
            {
                "key": key, "question": f"{key}?", "correct": correct, "source": "Quran 1:1",
                "options": {letter: f"{key} {letter}" for letter in "ABCD"}, "explanation": f"{key} because.",
            }
            for key, correct in (("one", "A"), ("two", "B"), ("three", "C"))
        ]
        self.arabic = {
            q["key"]: {
                "question": f"ar {q['question']}", "explanation": f"ar {q['explanation']}",
                "options": {letter: f"ar {option}" for letter, option in q["options"].items()},
            }
            for q in self.questions
        }

    def run(self, *args: str) -> None:
        (self.content_dir / "translations").mkdir(exist_ok=True)
        (self.content_dir / "questions.json").write_text(json.dumps(self.questions))
        (self.content_dir / "translations" / "arabic.json").write_text(json.dumps(self.arabic))
        assert seed.main(args) == 0


@pytest.fixture
def seeder(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Seeder:
    load_content = seed.load_content
    monkeypatch.setattr(seed, "load_content", lambda: load_content(tmp_path))
    monkeypatch.setattr(seed, "SessionLocal", sessionmaker(bind=engine, autoflush=False))
    monkeypatch.setattr(seed, "utc_now", lambda: NOW)
    return Seeder(tmp_path)


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #

def _auth_from_header(request: Request) -> JWTAuthorizationCredentials:
    return JWTAuthorizationCredentials(
        jwt_token="t", header={}, claims={"sub": request.headers["x-test-user"]}, signature="s", message="m"
    )


@pytest.fixture
def with_client(engine: Engine) -> Iterator[Callable[..., Any]]:
    """Run a coroutine function with a client of the real app on the test database."""
    async_engine = create_async_engine(DATABASE.set(drivername="postgresql+asyncpg"), poolclass=NullPool)
    sessions = async_sessionmaker(bind=async_engine, autoflush=False, expire_on_commit=False)

    async def session() -> AsyncIterator[AsyncSession]:
        async with sessions() as db:
            yield db

    def run(scenario: Callable[[httpx.AsyncClient], Awaitable[Any]]) -> Any:
        async def go() -> Any:
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await asyncio.wait_for(scenario(client), timeout=30)

        return asyncio.run(go())

    overrides = {get_db_async: session, auth: _auth_from_header, utc_now: lambda: NOW}
    with patch.dict(main.app.dependency_overrides, overrides):
        yield run


async def _get(client: httpx.AsyncClient, user: str = ALICE, day: date = TODAY, **params: Any) -> Dict[str, Any]:
    resp = await client.get(
        "/daily-quiz/today", params={"local_date": str(day), **params}, headers={"x-test-user": user}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _post(client: httpx.AsyncClient, question_id: int, selected: str, **overrides: Any) -> httpx.Response:
    body = {"local_date": str(TODAY), "question_id": question_id, "selected": selected, **overrides}
    return await client.post("/daily-quiz/answer", json=body, headers={"x-test-user": ALICE})


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "url",
    [
        "postgresql://u:p@db.example.supabase.co:5432/postgres",
        "postgresql://u:p@127.0.0.1.example.com/quiz_test",
        "postgresql://u:p@127.0.0.1/quiz_test?host=db.example.com",
        "postgresql:///quiz_test",
        "postgresql://u:p@localhost",
    ],
)
def test_other_hosts_are_refused(url: str) -> None:
    with pytest.raises(ValueError):
        local_database_url(url)


def test_migration_up_down_up(engine: Engine) -> None:
    assert TABLES <= _tables(engine)
    _alembic("downgrade", PREVIOUS_REVISION)
    assert not TABLES & _tables(engine)
    _alembic("upgrade", "head")
    assert TABLES <= _tables(engine)


def test_migration_matches_the_models(engine: Engine) -> None:
    def daily_quiz_only(obj: Any, name: str, type_: str, reflected: bool, compare_to: Any) -> bool:
        return type_ != "table" or name in TABLES

    with engine.connect() as conn:
        options = {"include_object": daily_quiz_only, "compare_type": True}
        context = MigrationContext.configure(conn, opts=options)
        assert compare_metadata(context, DailyQuizQuestion.metadata) == []


def test_row_level_security_is_on_with_no_policies(engine: Engine) -> None:
    with engine.connect() as conn:
        protected = conn.execute(text(
            "SELECT relname FROM pg_class WHERE relrowsecurity AND relnamespace = 'public'::regnamespace"
        )).scalars()
        assert set(protected) == TABLES
        assert conn.execute(text("SELECT count(*) FROM pg_policies WHERE schemaname = 'public'")).scalar() == 0


def test_dry_run_writes_nothing(engine: Engine, seeder: Seeder) -> None:
    seeder.run()
    assert _snapshot(engine) == {table: [] for table in TABLES}


def test_seeding_twice_changes_nothing(engine: Engine, seeder: Seeder) -> None:
    seeder.run("--apply", "--schedule-days", "5")
    first = _snapshot(engine)
    assert len(first["daily_quiz_questions"]) == len(first["daily_quiz_translations"]) == 3
    assert _schedule(engine) == {_day(0): 1, _day(1): 2, _day(2): 3, _day(3): 1, _day(4): 2}
    seeder.run("--apply", "--schedule-days", "5")
    assert _snapshot(engine) == first


def test_reseeding_updates_text_and_only_adds_dates(engine: Engine, seeder: Seeder) -> None:
    seeder.run("--apply", "--schedule-days", "2")
    before = _snapshot(engine)
    seeder.questions[0]["question"] = "one, reworded?"
    seeder.arabic["one"]["question"] = "ar one, reworded?"
    del seeder.questions[1], seeder.arabic["two"]  # gone from the files, never from the database
    seeder.run("--apply", "--schedule-days", "4")
    after = _snapshot(engine)

    one, two, three = after["daily_quiz_questions"]
    assert (one["id"], one["question"]) == (1, "one, reworded?")
    assert one["updated_at"] > before["daily_quiz_questions"][0]["updated_at"]
    assert [two, three] == before["daily_quiz_questions"][1:]
    assert [t["question"] for t in after["daily_quiz_translations"]] == ["ar one, reworded?", "ar two?", "ar three?"]
    assert _schedule(engine) == {_day(0): 1, _day(1): 2, _day(2): 3, _day(3): 1}


def test_deactivated_question_keeps_its_dates(
    engine: Engine, seeder: Seeder, with_client: Callable[..., Any]
) -> None:
    seeder.run("--apply", "--schedule-days", "3")
    seeder.questions[0]["active"] = False  # today's question
    seeder.run("--apply", "--schedule-days", "7")
    schedule = _schedule(engine)
    assert schedule[TODAY] == 1
    assert 1 not in [question_id for day, question_id in schedule.items() if day > TODAY]

    async def scenario(client: httpx.AsyncClient) -> None:
        assert (await _get(client))["question_id"] == 1
        assert (await _post(client, 1, "A")).json()["answer"]["is_correct"] is True

    with_client(scenario)


def test_concurrent_first_requests_agree_on_the_question(
    engine: Engine, seeder: Seeder, with_client: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seeder.run("--apply", "--schedule-days", "0")
    schedule_if_missing = DailyQuizRepository.schedule_if_missing
    picks = iter([1, 2, 3] * CONCURRENT)

    async def scenario(client: httpx.AsyncClient) -> List[Dict[str, Any]]:
        barrier = asyncio.Barrier(CONCURRENT)

        async def all_at_once(self: DailyQuizRepository, quiz_date: date, question_id: int) -> None:
            await barrier.wait()  # every request has found the date empty
            await schedule_if_missing(self, quiz_date, next(picks))

        monkeypatch.setattr(DailyQuizRepository, "schedule_if_missing", all_at_once)
        return await asyncio.gather(*(_get(client, user=f"user-{n}") for n in range(CONCURRENT)))

    bodies = with_client(scenario)
    schedule = _schedule(engine)
    assert list(schedule) == [TODAY]
    assert {body["question_id"] for body in bodies} == {schedule[TODAY]}


def test_concurrent_answers_store_one_row(
    engine: Engine, seeder: Seeder, with_client: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seeder.run("--apply")
    add_answer_if_missing = DailyQuizRepository.add_answer_if_missing

    async def scenario(client: httpx.AsyncClient) -> List[httpx.Response]:
        barrier = asyncio.Barrier(CONCURRENT)

        async def all_at_once(self: DailyQuizRepository, **answer: Any) -> None:
            await barrier.wait()
            await add_answer_if_missing(self, **answer)

        monkeypatch.setattr(DailyQuizRepository, "add_answer_if_missing", all_at_once)
        return await asyncio.gather(*(_post(client, 1, "ABCD"[n % 4]) for n in range(CONCURRENT)))

    responses = with_client(scenario)
    (row,) = _rows(engine, "daily_quiz_answers")
    assert {resp.status_code for resp in responses} == {200}
    assert {resp.text for resp in responses} == {responses[0].text}
    assert responses[0].json()["answer"]["selected"] == row["selected_letter"]
    assert row["is_correct"] == (row["selected_letter"] == "A")


def test_end_to_end(engine: Engine, seeder: Seeder, with_client: Callable[..., Any]) -> None:
    seeder.run("--apply")

    async def scenario(client: httpx.AsyncClient) -> None:
        # Midday UTC is already tomorrow at UTC+14, so both dates can be answered.
        before = await _get(client, language="arabic")
        assert before["question"] == "ar one?"
        assert before["options"][3] == {"letter": "D", "text": "ar one D"}
        assert before["answer"] is None
        assert before["streak"] == {"count": 0, "answered_today": False}
        assert (await _post(client, 2, "B")).status_code == 409

        answered = (await _post(client, 1, "B", language="arabic")).json()
        assert answered["answer"] == {
            "selected": "B", "correct": "A", "is_correct": False, "explanation": "ar one because.",
        }
        assert answered["streak"] == {"count": 1, "answered_today": True}
        assert (await _post(client, 1, "A", language="arabic")).json() == answered
        assert await _get(client, language="arabic") == answered

        tomorrow = await _get(client, day=_day(1), language="urdu")  # not translated
        assert (tomorrow["question"], tomorrow["answer"]) == ("two?", None)
        assert tomorrow["streak"] == {"count": 1, "answered_today": False}
        tomorrow = (await _post(client, 2, "B", local_date=str(_day(1)))).json()
        assert tomorrow["streak"] == {"count": 2, "answered_today": True}
        assert (await _get(client))["streak"] == {"count": 1, "answered_today": True}

        assert (await _get(client, user=BOB))["answer"] is None

    with_client(scenario)


def test_not_seeded_is_503(with_client: Callable[..., Any]) -> None:
    async def scenario(client: httpx.AsyncClient) -> httpx.Response:
        return await _post(client, 1, "A")

    assert with_client(scenario).status_code == 503


def test_account_deletion_removes_only_that_users_answers(engine: Engine, seeder: Seeder) -> None:
    seeder.run("--apply")
    with engine.connect() as conn:
        # The other tables it clears, visible to this connection only.
        for table in ("user_memory_profiles", "user_progress", "chat_sessions"):
            conn.execute(text(f"CREATE TEMP TABLE {table} (id bigint, user_id text)"))
        conn.execute(text(
            "INSERT INTO daily_quiz_answers (user_id, quiz_date, question_id, selected_letter, is_correct) "
            "VALUES ('alice-sub-uuid', '2026-12-30', 1, 'A', true), ('alice-sub-uuid', '2026-12-31', 1, 'A', true), "
            "('bob-sub-uuid', '2026-12-31', 1, 'A', true)"
        ))
        conn.commit()
        assert delete_user_data(ALICE, Session(bind=conn))["daily_quiz_answers"] == 2
    assert [row["user_id"] for row in _rows(engine, "daily_quiz_answers")] == [BOB]
