"""Who may call which route, and as whom.

- Quiz authoring and /admin/memory need an admin from ADMIN_USER_IDS.
- A `user_id` in the request body must be the caller.
- Chat history keys are always scoped to the caller.

No network, database or LLM: the JWKS fetch is stubbed, `get_db` yields a mock
and every service below the routes is patched.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

# core.auth fetches the Supabase JWKS over the network at import time.
with patch("requests.get") as _jwks_get:
    _jwks_get.return_value.json.return_value = {"keys": []}
    from core.auth import auth  # noqa: E402

import api.chat as chat_api  # noqa: E402
import api.hikmah as hikmah_api  # noqa: E402
import api.memory_admin as memory_admin_api  # noqa: E402
import api.primers as primers_api  # noqa: E402
from core.rate_limit import enforce_chat_rate_limit  # noqa: E402
from db.async_session import get_db_async  # noqa: E402
from db.session import get_db  # noqa: E402
from models.JWTBearer import JWTAuthorizationCredentials  # noqa: E402

ALICE = "alice-sub-uuid"
BOB = "bob-sub-uuid"
ADMIN = "admin-sub-uuid"


def _creds(sub: Optional[str]) -> JWTAuthorizationCredentials:
    return JWTAuthorizationCredentials(
        jwt_token="t", header={}, claims={"sub": sub} if sub else {}, signature="s", message="m"
    )


@pytest.fixture(autouse=True)
def _admins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADMIN_USER_IDS", ADMIN)


@pytest.fixture
def app() -> Iterator[FastAPI]:
    app = FastAPI()
    for router in (
        chat_api.chat_router,
        hikmah_api.hikmah_router,
        memory_admin_api.router,
        primers_api.primers_router,
    ):
        app.include_router(router)
    app.dependency_overrides[get_db] = lambda: MagicMock()
    app.dependency_overrides[get_db_async] = lambda: MagicMock()
    app.dependency_overrides[enforce_chat_rate_limit] = lambda: None
    yield app


def _client_as(app: FastAPI, sub: Optional[str]) -> TestClient:
    app.dependency_overrides[auth] = lambda: _creds(sub)
    return TestClient(app)


# --------------------------------------------------------------------------- #
# Quiz authoring: admins only
# --------------------------------------------------------------------------- #

QUESTION = {
    "id": 5,
    "lesson_content_id": 1,
    "prompt": "Q?",
    "order_position": 1,
    "choices": [
        {"id": 1, "choice_key": "A", "choice_text": "a", "order_position": 1},
        {"id": 2, "choice_key": "B", "choice_text": "b", "order_position": 2},
    ],
    "correct_choice_id": 1,
    "explanation": None,
    "tags": None,
    "is_active": True,
}
QUESTION_BODY = {
    "prompt": "Q?",
    "choices": [
        {"choice_key": "A", "choice_text": "a", "is_correct": True},
        {"choice_key": "B", "choice_text": "b"},
    ],
}
QUIZ = "/hikmah/pages/1/quiz-questions"

QUIZ_ADMIN_ROUTES = [
    ("POST", QUIZ, QUESTION_BODY, 201),
    ("GET", f"{QUIZ}/admin", None, 200),
    ("GET", f"{QUIZ}/5", None, 200),
    ("PUT", f"{QUIZ}/5", QUESTION_BODY, 200),
    ("PATCH", f"{QUIZ}/5", {"prompt": "New?"}, 200),
    ("DELETE", f"{QUIZ}/5", None, 204),
]
quiz_admin_routes = pytest.mark.parametrize(
    "method,path,body,ok_status", QUIZ_ADMIN_ROUTES, ids=[f"{r[0]} {r[1]}" for r in QUIZ_ADMIN_ROUTES]
)


@pytest.fixture
def quiz_service() -> Iterator[MagicMock]:
    with patch.object(hikmah_api, "HikmahQuizService") as service_cls:
        service = service_cls.return_value
        page = {"lesson_content_id": 1, "questions": [QUESTION]}
        service.get_questions_for_page.return_value = page
        service.list_questions_for_page_admin.return_value = page
        for name in ("create_question", "get_question_for_page", "replace_question", "patch_question"):
            getattr(service, name).return_value = QUESTION
        yield service_cls


@quiz_admin_routes
def test_quiz_authoring_is_403_for_an_ordinary_user(
    app: FastAPI, quiz_service: MagicMock, method: str, path: str, body: Any, ok_status: int
) -> None:
    resp = _client_as(app, ALICE).request(method, path, json=body)
    assert resp.status_code == 403, resp.text
    quiz_service.assert_not_called()


@quiz_admin_routes
def test_quiz_authoring_works_for_an_admin(
    app: FastAPI, quiz_service: MagicMock, method: str, path: str, body: Any, ok_status: int
) -> None:
    resp = _client_as(app, ADMIN).request(method, path, json=body)
    assert resp.status_code == ok_status, resp.text
    quiz_service.assert_called_once()


@quiz_admin_routes
def test_quiz_authoring_is_403_for_everyone_without_admins(
    app: FastAPI, quiz_service: MagicMock, monkeypatch: pytest.MonkeyPatch,
    method: str, path: str, body: Any, ok_status: int,
) -> None:
    monkeypatch.setenv("ADMIN_USER_IDS", "")
    resp = _client_as(app, ADMIN).request(method, path, json=body)
    assert resp.status_code == 403, resp.text
    quiz_service.assert_not_called()


def test_learner_can_read_quiz_questions(app: FastAPI, quiz_service: MagicMock) -> None:
    resp = _client_as(app, ALICE).get(QUIZ, params={"language": "urdu"})
    assert resp.status_code == 200
    assert resp.json()["questions"][0]["id"] == 5
    quiz_service.return_value.get_questions_for_page.assert_called_once_with(1, language="urdu")


def test_learner_can_submit_a_quiz_answer(app: FastAPI) -> None:
    with patch.object(hikmah_api, "process_quiz_submission_background") as process:
        resp = _client_as(app, ALICE).post(
            "/hikmah/pages/1/quiz-submit",
            json={"user_id": ALICE, "question_id": 5, "selected_choice_id": 1},
        )
    assert resp.status_code == 202
    process.assert_called_once_with(1, ALICE, 5, 1, None)


# --------------------------------------------------------------------------- #
# Memory admin: admins only, dashboard included, no self-access
# --------------------------------------------------------------------------- #

MEMORY_ROUTES = [
    "/admin/memory/dashboard",
    f"/admin/memory/{BOB}/profile",
    f"/admin/memory/{BOB}/notes",
    f"/admin/memory/{BOB}/events",
    f"/admin/memory/{BOB}/consolidations",
]


@pytest.fixture
def memory_repos() -> Iterator[SimpleNamespace]:
    profile = SimpleNamespace(
        id=1, user_id=BOB, memory_version=1, total_interactions=0, last_significant_update=None,
        learning_notes=[{"id": "n1", "content": "private"}], knowledge_notes=[], interest_notes=[],
        behavior_notes=[], preference_notes=[],
    )
    with patch.object(memory_admin_api, "profile_repo") as profiles, \
         patch.object(memory_admin_api, "consolidation_repo") as consolidations:
        profiles.get_by_user_id.return_value = profile
        consolidations.list_recent.return_value = []
        yield SimpleNamespace(profiles=profiles, consolidations=consolidations)


@pytest.mark.parametrize("path", MEMORY_ROUTES)
@pytest.mark.parametrize("caller", [ALICE, BOB], ids=["other-user", "self"])
def test_memory_admin_is_403_for_an_ordinary_user(
    app: FastAPI, memory_repos: SimpleNamespace, path: str, caller: str
) -> None:
    resp = _client_as(app, caller).get(path)
    assert resp.status_code == 403, resp.text
    memory_repos.profiles.get_by_user_id.assert_not_called()
    memory_repos.consolidations.list_recent.assert_not_called()


@pytest.mark.parametrize("path", MEMORY_ROUTES)
def test_memory_admin_works_for_an_admin(
    app: FastAPI, memory_repos: SimpleNamespace, path: str
) -> None:
    assert _client_as(app, ADMIN).get(path).status_code == 200


@pytest.mark.parametrize("path", MEMORY_ROUTES)
def test_memory_admin_is_403_for_everyone_without_admins(
    app: FastAPI, memory_repos: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.delenv("ADMIN_USER_IDS", raising=False)
    assert _client_as(app, ADMIN).get(path).status_code == 403
    memory_repos.profiles.get_by_user_id.assert_not_called()
