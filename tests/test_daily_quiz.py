"""The question of the day: rules, API contract and account deletion.

No network and no database: the JWKS fetch is stubbed and an in-memory
repository stands in for Postgres. The queries themselves are covered by
tests/db/test_daily_quiz_db.py.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# core.auth fetches the Supabase JWKS over the network at import time.
with patch("requests.get") as _jwks_get:
    _jwks_get.return_value.json.return_value = {"keys": []}
    from core.auth import auth  # noqa: E402

import api.daily_quiz as daily_quiz_api  # noqa: E402
from db.async_session import get_db_async  # noqa: E402
from db.models.daily_quiz import DailyQuizQuestion, DailyQuizTranslation  # noqa: E402
from models.JWTBearer import JWTAuthorizationCredentials, JWTBearer, JWKS  # noqa: E402
from services.account_service import delete_user_data  # noqa: E402
from services.daily_quiz_service import (  # noqa: E402
    DailyQuizService,
    compute_streak,
    is_current_local_date,
    utc_now,
    without_neighbours,
)

ALICE = "alice-sub-uuid"
BOB = "bob-sub-uuid"
TODAY = date(2026, 12, 31)
NOON = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
SEA, FISH, ARK = 11, 12, 13


def _day(offset: int) -> date:
    return TODAY + timedelta(days=offset)


def _question(id: int, correct: str = "C", **overrides: Any) -> DailyQuizQuestion:
    fields: Dict[str, Any] = dict(
        id=id, key=f"q{id}", question=f"Question {id}?", option_a="Isa", option_b="Nuh",
        option_c="Musa", option_d="Ibrahim", correct_letter=correct,
        explanation="Because of the staff.", source="Quran 26:63", is_active=True,
    )
    return DailyQuizQuestion(**{**fields, **overrides})


class FakeRepository:
    """DailyQuizRepository over dicts, with the same do-nothing-on-conflict writes."""

    def __init__(self) -> None:
        self.questions = {q.id: q for q in (_question(SEA), _question(FISH, "A"), _question(ARK, "B"))}
        self.schedule: Dict[date, int] = {TODAY: SEA}
        self.translations: Dict[Tuple[int, str], DailyQuizTranslation] = {}
        self.answers: Dict[Tuple[str, date], str] = {}

    async def scheduled_question(self, quiz_date: date) -> Optional[DailyQuizQuestion]:
        return self.questions.get(self.schedule.get(quiz_date))

    async def active_question_ids(self) -> List[int]:
        return [q.id for q in self.questions.values() if q.is_active]

    async def question_ids_on(self, dates: Sequence[date]) -> List[int]:
        return [self.schedule[d] for d in dates if d in self.schedule]

    async def schedule_if_missing(self, quiz_date: date, question_id: int) -> None:
        self.schedule.setdefault(quiz_date, question_id)

    async def translation(self, question_id: int, language: str) -> Optional[DailyQuizTranslation]:
        return self.translations.get((question_id, language))

    async def selected_letters(self, user_id: str, up_to: date) -> Dict[date, str]:
        return {d: letter for (user, d), letter in self.answers.items() if user == user_id and d <= up_to}

    async def add_answer_if_missing(
        self, *, user_id: str, quiz_date: date, question_id: int, selected_letter: str, is_correct: bool
    ) -> None:
        self.answers.setdefault((user_id, quiz_date), selected_letter)


@pytest.fixture
def repo() -> FakeRepository:
    return FakeRepository()


@pytest.fixture
def app(repo: FakeRepository) -> Iterator[FastAPI]:
    app = FastAPI()
    app.include_router(daily_quiz_api.router)
    app.dependency_overrides[daily_quiz_api.get_repository] = lambda: repo
    app.dependency_overrides[get_db_async] = lambda: MagicMock()
    app.dependency_overrides[utc_now] = lambda: NOON
    yield app


def _client_as(app: FastAPI, sub: Optional[str]) -> TestClient:
    app.dependency_overrides[auth] = lambda: JWTAuthorizationCredentials(
        jwt_token="t", header={}, claims={"sub": sub} if sub else {}, signature="s", message="m"
    )
    return TestClient(app)


@pytest.fixture
def alice(app: FastAPI) -> TestClient:
    return _client_as(app, ALICE)


def _get(client: TestClient, local_date: Any = TODAY, **params: Any) -> Any:
    return client.get("/daily-quiz/today", params={"local_date": str(local_date), **params})


def _post(client: TestClient, selected: str = "B", **overrides: Any) -> Any:
    body = {"local_date": str(TODAY), "question_id": SEA, "selected": selected, "language": "english"}
    return client.post("/daily-quiz/answer", json={**body, **overrides})


# --------------------------------------------------------------------------- #
# Rules
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "now,first,last",
    [
        # UTC-12 reaches a new date at 12:00 UTC, UTC+14 at 10:00 UTC.
        (datetime(2026, 12, 31, 9, 59, 59, tzinfo=timezone.utc), _day(-1), _day(0)),
        (datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc), _day(-1), _day(1)),
        (datetime(2026, 12, 31, 11, 59, 59, tzinfo=timezone.utc), _day(-1), _day(1)),
        (datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc), _day(0), _day(1)),
        # The same instant as 10:00 UTC, on a clock that is not in UTC.
        (datetime(2026, 12, 31, 5, 0, tzinfo=timezone(timedelta(hours=-5))), _day(-1), _day(1)),
    ],
)
def test_local_date_window(now: datetime, first: date, last: date) -> None:
    accepted = [_day(n) for n in range(-3, 4) if is_current_local_date(_day(n), now)]
    assert (accepted[0], accepted[-1]) == (first, last)


@pytest.mark.parametrize(
    "answered,count,answered_today",
    [
        ([], 0, False),
        ([0], 1, True),
        ([-1], 1, False),
        ([-3, -2, -1], 3, False),
        ([-3, -2, -1, 0], 4, True),
        ([-3, -2], 0, False),  # missed yesterday
        ([-3, -2, 0], 1, True),  # starts again after a gap
        ([-2, -1, 1], 2, False),  # a later date (user flew west) is ignored
        ([1], 0, False),
    ],
)
def test_streak(answered: List[int], count: int, answered_today: bool) -> None:
    streak = compute_streak({_day(n) for n in answered}, TODAY)
    assert (streak.count, streak.answered_today) == (count, answered_today)


def test_streak_crosses_a_leap_day() -> None:
    days = {date(2028, 2, 28), date(2028, 2, 29), date(2028, 3, 1)}
    assert compute_streak(days, date(2028, 3, 1)).count == 3


def test_neighbours_are_avoided_unless_nothing_else_is_left() -> None:
    assert without_neighbours([SEA, FISH, ARK], [SEA, ARK]) == [FISH]
    assert without_neighbours([SEA], [SEA]) == [SEA]


async def _picked_for_tomorrow(repo: FakeRepository) -> Tuple[List[int], int]:
    """The candidates offered to the random choice, and the question served."""
    offered: List[int] = []

    def choose(candidates: Sequence[int]) -> int:
        offered.extend(candidates)
        return candidates[-1]

    service = DailyQuizService(repo, NOON, choose=choose)  # type: ignore[arg-type]
    quiz = await service.get_quiz(user_id=ALICE, local_date=_day(1), language="english")
    return offered, quiz.question_id


@pytest.mark.asyncio
async def test_unscheduled_date_gets_a_random_active_question_and_keeps_it(repo: FakeRepository) -> None:
    repo.questions[14] = _question(14, is_active=False)
    repo.questions[15] = _question(15)
    repo.schedule[_day(2)] = FISH
    offered, served = await _picked_for_tomorrow(repo)
    assert offered == [ARK, 15]  # not the inactive one, nor the neighbours SEA and FISH
    assert served == repo.schedule[_day(1)] == 15
    assert await _picked_for_tomorrow(repo) == ([], 15)


@pytest.mark.asyncio
async def test_the_stored_question_wins_when_another_request_saved_first(repo: FakeRepository) -> None:
    async def lose_the_race(quiz_date: date, question_id: int) -> None:
        assert question_id != FISH
        repo.schedule[quiz_date] = FISH

    repo.schedule_if_missing = lose_the_race  # type: ignore[method-assign]
    _, served = await _picked_for_tomorrow(repo)
    assert served == FISH


# --------------------------------------------------------------------------- #
# GET /daily-quiz/today
# --------------------------------------------------------------------------- #

def test_unanswered_response_shape(alice: TestClient) -> None:
    resp = _get(alice)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "quiz_date": "2026-12-31",
        "question_id": SEA,
        "question": "Question 11?",
        "options": [
            {"letter": "A", "text": "Isa"},
            {"letter": "B", "text": "Nuh"},
            {"letter": "C", "text": "Musa"},
            {"letter": "D", "text": "Ibrahim"},
        ],
        "source": "Quran 26:63",
        "answer": None,
        "streak": {"count": 0, "answered_today": False},
    }


@pytest.mark.parametrize("language", ["english", "arabic"])
def test_nothing_reveals_the_answer_before_answering(
    app: FastAPI, repo: FakeRepository, language: str
) -> None:
    """The body must not change with the correct letter or contain the explanation."""
    repo.translations[SEA, "arabic"] = DailyQuizTranslation(question="سؤال", explanation="شرح")
    repo.answers[BOB, TODAY] = "C"  # someone else having answered changes nothing
    client = _client_as(app, ALICE)
    bodies = set()
    for letter in "ABCD":
        repo.questions[SEA].correct_letter = letter
        resp = _get(client, language=language)
        assert resp.status_code == 200
        bodies.add(resp.text)
    assert len(bodies) == 1
    (body,) = bodies
    for secret in ("correct", "explanation", "Because of the staff.", "شرح"):
        assert secret not in body


def test_rejected_answers_do_not_reveal_the_answer(alice: TestClient) -> None:
    for resp in (_post(alice, question_id=FISH), _post(alice, selected="E"), _post(alice, local_date="2020-01-01")):
        assert resp.status_code in (409, 422)
        assert "Because of the staff." not in resp.text and "correct" not in resp.text


def test_answered_response_includes_the_answer(alice: TestClient, repo: FakeRepository) -> None:
    repo.answers = {(ALICE, _day(-1)): "A", (ALICE, TODAY): "B", (BOB, _day(-2)): "A"}
    body = _get(alice).json()
    assert body["answer"] == {
        "selected": "B", "correct": "C", "is_correct": False, "explanation": "Because of the staff.",
    }
    assert body["streak"] == {"count": 2, "answered_today": True}


def test_correctness_follows_the_current_correct_letter(alice: TestClient, repo: FakeRepository) -> None:
    assert _post(alice, "B").json()["answer"]["is_correct"] is False
    repo.questions[SEA].correct_letter = "B"
    answer = _get(alice).json()["answer"]
    assert (answer["correct"], answer["is_correct"]) == ("B", True)


def test_translation_falls_back_to_english_per_field(alice: TestClient, repo: FakeRepository) -> None:
    repo.translations[SEA, "arabic"] = DailyQuizTranslation(
        question="سؤال", option_a="عيسى", option_b=None, option_c="  ", option_d="إبراهيم", explanation=None
    )
    repo.answers[ALICE, TODAY] = "C"
    body = _get(alice, language="Arabic").json()
    assert body["question"] == "سؤال"
    assert [o["text"] for o in body["options"]] == ["عيسى", "Nuh", "Musa", "إبراهيم"]
    assert body["answer"]["explanation"] == "Because of the staff."
    assert body["source"] == "Quran 26:63"


def test_untranslated_language_is_all_english(alice: TestClient) -> None:
    assert _get(alice, language="bahasa melayu").json() == _get(alice).json()


# --------------------------------------------------------------------------- #
# POST /daily-quiz/answer
# --------------------------------------------------------------------------- #

def test_first_answer_is_final(alice: TestClient, repo: FakeRepository) -> None:
    repo.answers[ALICE, _day(-1)] = "A"
    first = _post(alice, "C")
    assert first.status_code == 200, first.text
    assert first.json()["answer"]["is_correct"] is True
    assert first.json()["streak"] == {"count": 2, "answered_today": True}
    again = _post(alice, "A")
    assert again.status_code == 200
    assert again.json() == first.json() == _get(alice).json()


def test_answer_is_localized(alice: TestClient, repo: FakeRepository) -> None:
    repo.translations[SEA, "urdu"] = DailyQuizTranslation(explanation="وضاحت")
    assert _post(alice, language="urdu").json()["answer"]["explanation"] == "وضاحت"


def test_409_when_the_question_is_not_the_scheduled_one(alice: TestClient, repo: FakeRepository) -> None:
    assert _post(alice, question_id=FISH).status_code == 409
    assert repo.answers == {}


@pytest.mark.parametrize("selected", ["E", "c", "", None])
def test_422_for_an_unknown_option(alice: TestClient, repo: FakeRepository, selected: Any) -> None:
    assert _post(alice, selected=selected).status_code == 422
    assert repo.answers == {}


# --------------------------------------------------------------------------- #
# Both endpoints
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "now,local_date,status",
    [
        (datetime(2026, 12, 31, 11, 59, tzinfo=timezone.utc), _day(-1), 200),  # still the 30th at UTC-12
        (datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc), _day(-1), 422),
        (datetime(2026, 12, 31, 9, 59, tzinfo=timezone.utc), _day(1), 422),
        (datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc), _day(1), 200),  # already the 1st at UTC+14
        (NOON, date.min, 422),
        (NOON, date.max, 422),
        (NOON, "tomorrow", 422),
    ],
)
def test_422_outside_the_window(
    app: FastAPI, alice: TestClient, repo: FakeRepository, now: datetime, local_date: Any, status: int
) -> None:
    repo.schedule = {_day(-1): SEA, _day(1): SEA}
    app.dependency_overrides[utc_now] = lambda: now
    assert _get(alice, local_date).status_code == status
    assert _post(alice, local_date=str(local_date)).status_code == status
    assert len(repo.schedule) == 2  # a rejected date is never given a question


def test_422_for_an_unknown_language(alice: TestClient) -> None:
    assert _get(alice, language="klingon").status_code == 422
    assert _post(alice, language="klingon").status_code == 422


def test_503_when_there_are_no_questions(alice: TestClient, repo: FakeRepository) -> None:
    repo.schedule = {}
    for question in repo.questions.values():
        question.is_active = False
    assert _get(alice).status_code == 503
    assert _post(alice).status_code == 503


def test_403_without_a_token(app: FastAPI, repo: FakeRepository) -> None:
    app.dependency_overrides[auth] = JWTBearer(JWKS(keys=[]))  # as in production, whatever ENV is here
    client = TestClient(app)
    assert _get(client).status_code == 403
    assert _post(client).status_code == 403
    no_identity = _client_as(app, None)
    assert _get(no_identity).status_code == 403
    assert _post(no_identity).status_code == 403
    assert repo.answers == {}


def test_the_user_comes_from_the_token(app: FastAPI, repo: FakeRepository) -> None:
    assert _post(_client_as(app, ALICE), user_id=BOB).status_code == 200
    assert repo.answers == {(ALICE, TODAY): "B"}
    assert _get(_client_as(app, BOB), user_id=ALICE).json()["answer"] is None


def test_routes_are_registered_in_the_app() -> None:
    import main

    routes = {(route.path, *route.methods) for route in main.app.routes if hasattr(route, "methods")}
    assert {("/daily-quiz/today", "GET"), ("/daily-quiz/answer", "POST")} <= routes


# --------------------------------------------------------------------------- #
# Account deletion
# --------------------------------------------------------------------------- #

def test_account_deletion_removes_daily_quiz_answers() -> None:
    db = MagicMock()
    db.execute.return_value = SimpleNamespace(rowcount=3, fetchall=lambda: [])
    deleted = delete_user_data(ALICE, db)
    statements = {str(call.args[0]): call.args[1] for call in db.execute.call_args_list}
    assert statements["DELETE FROM daily_quiz_answers WHERE user_id = :user_id"] == {"user_id": ALICE}
    assert deleted["daily_quiz_answers"] == 3
    db.commit.assert_called_once()
