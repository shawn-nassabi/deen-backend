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


# --------------------------------------------------------------------------- #
# Body `user_id` must be the caller
# --------------------------------------------------------------------------- #

PRIMER_RESULT = {
    "personalized_bullets": ["a", "b"], "generated_at": None, "from_cache": False,
    "stale": False, "personalized_available": True,
}
ELABORATE_BODY = {
    "selected_text": "Tawhid", "context_text": "ctx", "hikmah_tree_name": "tree",
    "lesson_name": "lesson", "lesson_summary": "sum",
}
ELABORATE = "/hikmah/elaborate/stream"


@pytest.fixture
def downstream() -> Iterator[SimpleNamespace]:
    """Everything the identity-taking routes start once the caller is accepted."""
    primer_calls: list[Dict[str, Any]] = []

    async def stream_primer(**kwargs: Any):
        primer_calls.append(kwargs)
        yield {"type": "bullet", "index": 0, "content": "x"}

    with patch.object(primers_api, "PrimerService") as primer_cls, \
         patch.object(primers_api, "SessionLocal") as session_local, \
         patch.object(primers_api, "lesson_crud") as lesson_crud, \
         patch.object(hikmah_api, "process_quiz_submission_background") as process_quiz, \
         patch.object(
             hikmah_api.pipeline, "hikmah_elaboration_pipeline_streaming",
             AsyncMock(side_effect=lambda **_: StreamingResponse(iter(["ok"]))),
         ) as elaborate:
        primer_cls.return_value.generate_personalized_primer = AsyncMock(return_value=PRIMER_RESULT)
        primer_cls.return_value.stream_personalized_primer = stream_primer
        yield SimpleNamespace(
            primer_cls=primer_cls, primer_calls=primer_calls, session_local=session_local,
            lesson_crud=lesson_crud, process_quiz=process_quiz, elaborate=elaborate,
        )


def _assert_nothing_started(downstream: SimpleNamespace) -> None:
    downstream.primer_cls.assert_not_called()
    downstream.session_local.assert_not_called()
    downstream.lesson_crud.get.assert_not_called()
    downstream.process_quiz.assert_not_called()
    downstream.elaborate.assert_not_called()


@pytest.mark.parametrize("caller,claimed", [(ALICE, BOB), (ALICE, ""), (None, BOB)],
                         ids=["other-user", "empty", "no-sub"])
@pytest.mark.parametrize(
    "path,body",
    [
        ("/primers/personalized", {"lesson_id": 1}),
        ("/primers/personalized/stream", {"lesson_id": 1}),
        ("/hikmah/pages/1/quiz-submit", {"question_id": 5, "selected_choice_id": 1}),
        (ELABORATE, ELABORATE_BODY),
    ],
    ids=["primer", "primer-stream", "quiz-submit", "elaborate"],
)
def test_foreign_body_user_id_is_403_and_starts_nothing(
    app: FastAPI, downstream: SimpleNamespace, path: str, body: Dict[str, Any],
    caller: Optional[str], claimed: str,
) -> None:
    resp = _client_as(app, caller).post(path, json={**body, "user_id": claimed})
    assert resp.status_code == 403, resp.text
    _assert_nothing_started(downstream)


def test_own_user_id_reaches_the_primer_service(app: FastAPI, downstream: SimpleNamespace) -> None:
    client = _client_as(app, ALICE)
    body = {"user_id": ALICE, "lesson_id": 1}

    assert client.post("/primers/personalized", json=body).json()["personalized_available"] is True
    generate = downstream.primer_cls.return_value.generate_personalized_primer
    assert generate.await_args.kwargs["user_id"] == ALICE

    resp = client.post("/primers/personalized/stream", json=body)
    assert '"success": true' in resp.text
    assert [c["user_id"] for c in downstream.primer_calls] == [ALICE]


def test_own_user_id_reaches_elaborate(app: FastAPI, downstream: SimpleNamespace) -> None:
    resp = _client_as(app, ALICE).post(ELABORATE, json={**ELABORATE_BODY, "user_id": ALICE})
    assert resp.status_code == 200
    assert downstream.elaborate.await_args.kwargs["user_id"] == ALICE


def test_elaborate_without_user_id_takes_no_memory_notes(
    app: FastAPI, downstream: SimpleNamespace
) -> None:
    resp = _client_as(app, ALICE).post(ELABORATE, json=ELABORATE_BODY)
    assert resp.status_code == 200
    assert downstream.elaborate.await_args.kwargs["user_id"] is None


# --------------------------------------------------------------------------- #
# Chat: history keys are scoped to the caller
# --------------------------------------------------------------------------- #

VICTIM_KEY = f"{BOB}:thread-1"


@pytest.fixture
def chat() -> Iterator[SimpleNamespace]:
    async def hydrate(_db: Any, *, user_id: str, session_id: str) -> str:
        return f"{user_id}:{session_id}"

    persistence = chat_api.chat_persistence_service
    with patch.object(chat_api.pipeline, "chat_pipeline", return_value="answer") as legacy, \
         patch.object(chat_api.pipeline, "chat_pipeline_streaming",
                      side_effect=lambda *_: StreamingResponse(iter(["ok"]))) as legacy_stream, \
         patch.object(chat_api.pipeline_langgraph, "chat_pipeline_agentic",
                      AsyncMock(return_value={"response": "answer"})) as agentic, \
         patch.object(chat_api.pipeline_langgraph, "chat_pipeline_streaming_agentic",
                      AsyncMock(side_effect=lambda **_: StreamingResponse(iter(["ok"])))) as agentic_stream, \
         patch.object(persistence, "hydrate_runtime_history_if_empty", AsyncMock(side_effect=hydrate)) as hydrate_mock, \
         patch.object(persistence, "persist_user_message", AsyncMock()) as persist, \
         patch.object(persistence, "wrap_streaming_response_for_persistence",
                      side_effect=lambda response, **_: response), \
         patch.object(persistence, "list_sessions", AsyncMock(return_value=([], 0))) as list_sessions, \
         patch.object(persistence, "get_session_with_messages", AsyncMock(return_value=None)) as get_saved, \
         patch.object(chat_api, "make_history") as make_history:
        yield SimpleNamespace(
            legacy=legacy, legacy_stream=legacy_stream, agentic=agentic, agentic_stream=agentic_stream,
            hydrate=hydrate_mock, persist=persist, list_sessions=list_sessions, get_saved=get_saved,
            make_history=make_history,
        )


def _session_keys_used(chat: SimpleNamespace) -> list[str]:
    """Every history key that reached a pipeline."""
    return (
        [c.args[1] for c in chat.legacy.call_args_list]
        + [c.args[1] for c in chat.legacy_stream.call_args_list]
        + [c.kwargs["session_id"] for c in chat.agentic.await_args_list]
        + [c.kwargs["session_id"] for c in chat.agentic_stream.await_args_list]
    )


CHAT_POSTS = ["/chat/", "/chat/stream", "/chat/agentic", "/chat/stream/agentic"]


@pytest.mark.parametrize("session_id", ["thread-1", VICTIM_KEY], ids=["plain", "victim-prefixed"])
@pytest.mark.parametrize("path", CHAT_POSTS)
def test_chat_history_key_is_scoped_to_the_caller(
    app: FastAPI, chat: SimpleNamespace, path: str, session_id: str
) -> None:
    resp = _client_as(app, ALICE).post(
        path, json={"user_query": "q", "session_id": session_id, "language": "english"}
    )
    assert resp.status_code == 200, resp.text
    assert _session_keys_used(chat) == [f"{ALICE}:{session_id}"]


@pytest.mark.parametrize(
    "method,path",
    [("POST", p) for p in CHAT_POSTS]
    + [("DELETE", "/chat/session/thread-1"), ("GET", "/chat/saved"), ("GET", "/chat/saved/thread-1")],
)
def test_chat_without_a_user_id_in_the_token_is_403(
    app: FastAPI, chat: SimpleNamespace, method: str, path: str
) -> None:
    body = {"user_query": "q", "session_id": VICTIM_KEY, "language": "english"}
    resp = _client_as(app, None).request(method, path, json=body if method == "POST" else None)
    assert resp.status_code == 403, resp.text
    for mock in vars(chat).values():
        mock.assert_not_called()


@pytest.mark.parametrize("session_id", ["thread-1", VICTIM_KEY], ids=["plain", "victim-prefixed"])
def test_clearing_a_session_only_touches_the_callers_key(
    app: FastAPI, chat: SimpleNamespace, session_id: str
) -> None:
    resp = _client_as(app, ALICE).delete(f"/chat/session/{session_id}")
    assert resp.status_code == 200
    chat.make_history.assert_called_once_with(f"{ALICE}:{session_id}")
    chat.make_history.return_value.clear.assert_called_once_with()


@pytest.mark.parametrize("path", CHAT_POSTS)
def test_missing_session_id_is_still_400(app: FastAPI, chat: SimpleNamespace, path: str) -> None:
    resp = _client_as(app, ALICE).post(
        path, json={"user_query": "q", "session_id": "  ", "language": "english"}
    )
    assert resp.status_code == 400
    assert _session_keys_used(chat) == []
