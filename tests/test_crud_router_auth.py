"""Auth + ownership on the CRUD routers in `db/routers/`.

- Every route needs a token (403 without one, like JWTBearer elsewhere).
- /user-progress and /users only expose the caller's own data.
- Writes to shared content (lessons, lesson-content, hikmah-trees) need an
  admin listed in ADMIN_USER_IDS.

No network and no database: JWKS fetch is stubbed, `get_db` yields a fake
session, and the CRUD helpers are patched per test.
"""
from __future__ import annotations

import operator
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.sql.elements import BinaryExpression, BindParameter
from sqlalchemy.sql.functions import Function

# core.auth fetches the Supabase JWKS over the network at import time.
with patch("requests.get") as _jwks_get:
    _jwks_get.return_value.json.return_value = {"keys": []}
    from core.auth import auth  # noqa: E402

from db.crud.hikmah_trees import hikmah_tree_crud  # noqa: E402
from db.crud.lessons import lesson_crud  # noqa: E402
from db.crud.user_progress import user_progress_crud  # noqa: E402
from db.crud.users import user_crud  # noqa: E402
from db.models.user_progress import UserProgress  # noqa: E402
from db.models.users import User  # noqa: E402
from db.routers import (  # noqa: E402
    hikmah_trees as hikmah_trees_router,
    lesson_content as lesson_content_router,
    lessons as lessons_router,
    user_progress as user_progress_router,
    users as users_router,
)
from db.session import get_db  # noqa: E402
from models.JWTBearer import JWTAuthorizationCredentials  # noqa: E402

ALICE = "alice-sub-uuid"
BOB = "bob-sub-uuid"
ADMIN = "admin-sub-uuid"


# ---------------------------------------------------------------------------
# Fake session: db.query(Model).filter(...).order_by(...).offset().limit().all()
# evaluates simple equality filters in Python over in-memory rows.
# ---------------------------------------------------------------------------

def _eval(expr: Any, row: Any) -> bool:
    assert isinstance(expr, BinaryExpression) and expr.operator is operator.eq, expr
    left, right = expr.left, expr.right
    assert isinstance(right, BindParameter)
    if isinstance(left, Function):  # func.lower(column)
        (col,) = list(left.clauses)
        value = (getattr(row, col.key) or "").lower()
    else:
        value = getattr(row, left.key)
    return value == right.value


class FakeQuery:
    def __init__(self, rows: List[Any]):
        self.rows = rows
        self.criteria: List[Any] = []

    def filter(self, *criteria: Any) -> "FakeQuery":
        self.criteria.extend(criteria)
        return self

    def order_by(self, *_: Any) -> "FakeQuery":
        return self

    def offset(self, _: int) -> "FakeQuery":
        return self

    def limit(self, _: int) -> "FakeQuery":
        return self

    def all(self) -> List[Any]:
        return [r for r in self.rows if all(_eval(c, r) for c in self.criteria)]


class FakeSession:
    def __init__(self, tables: Dict[Any, List[Any]]):
        self.tables = tables

    def query(self, model: Any) -> FakeQuery:
        return FakeQuery(self.tables.get(model, []))


def _progress(id: int, user_id: str, lesson_id: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        id=id, user_id=user_id, lesson_id=lesson_id, content_id=None, hikmah_tree_id=1,
        is_completed=False, percent_complete=10.0, last_position=None, notes=None,
        meta=None, updated_at=None, created_at=None,
    )


def _user(id: int, email: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=id, email=email, password_hash=None, display_name=email.split("@")[0],
        avatar_url=None, role=None, is_active=True, created_at=None, updated_at=None,
    )


PROGRESS_ROWS = [_progress(1, ALICE), _progress(2, BOB), _progress(3, ALICE, lesson_id=2)]
USER_ROWS = [_user(10, "alice@example.com"), _user(11, "bob@example.com")]


def _creds(sub: str, email: Optional[str] = None) -> JWTAuthorizationCredentials:
    claims = {"sub": sub}
    if email:
        claims["email"] = email
    return JWTAuthorizationCredentials(
        jwt_token="t", header={}, claims=claims, signature="s", message="m"
    )


@pytest.fixture
def app() -> Iterator[FastAPI]:
    app = FastAPI()
    for r in (users_router, lessons_router, lesson_content_router, user_progress_router, hikmah_trees_router):
        app.include_router(r.router)

    def fake_get_db():
        yield FakeSession({UserProgress: PROGRESS_ROWS, User: USER_ROWS})

    app.dependency_overrides[get_db] = fake_get_db
    yield app


@pytest.fixture(autouse=True)
def _no_admins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADMIN_USER_IDS", f" {ADMIN} , other-admin ")


def _client_as(app: FastAPI, sub: str, email: Optional[str] = None) -> TestClient:
    app.dependency_overrides[auth] = lambda: _creds(sub, email)
    return TestClient(app)


# ---------------------------------------------------------------------------
# No token -> 403 on every router (real JWTBearer, ENV=test => strict)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/users"),
        ("GET", "/users/10"),
        ("POST", "/users"),
        ("GET", "/lessons"),
        ("GET", "/lessons/1"),
        ("POST", "/lessons"),
        ("DELETE", "/lessons/1"),
        ("GET", "/lesson-content"),
        ("PATCH", "/lesson-content/1"),
        ("GET", "/user-progress"),
        ("GET", "/user-progress/1"),
        ("POST", "/user-progress"),
        ("PATCH", "/user-progress/1"),
        ("DELETE", "/user-progress/1"),
        ("GET", "/hikmah-trees"),
        ("GET", "/hikmah-trees/1"),
        ("DELETE", "/hikmah-trees/1"),
    ],
)
def test_no_token_is_403(app: FastAPI, method: str, path: str) -> None:
    client = TestClient(app)
    resp = client.request(method, path, json={})
    assert resp.status_code == 403, resp.text


def test_invalid_token_is_403(app: FastAPI) -> None:
    client = TestClient(app)
    resp = client.get("/user-progress", headers={"Authorization": "Bearer not.a.jwt"})
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# /user-progress ownership
# ---------------------------------------------------------------------------

def test_list_progress_only_returns_callers_rows(app: FastAPI) -> None:
    resp = _client_as(app, ALICE).get("/user-progress")
    assert resp.status_code == 200
    assert {row["id"] for row in resp.json()} == {1, 3}
    assert all(row["user_id"] == ALICE for row in resp.json())


def test_list_progress_with_own_user_id_param(app: FastAPI) -> None:
    resp = _client_as(app, ALICE).get("/user-progress", params={"user_id": ALICE, "lesson_id": 2})
    assert resp.status_code == 200
    assert [row["id"] for row in resp.json()] == [3]


def test_list_progress_for_another_user_is_403(app: FastAPI) -> None:
    resp = _client_as(app, ALICE).get("/user-progress", params={"user_id": BOB})
    assert resp.status_code == 403


def test_get_own_progress(app: FastAPI) -> None:
    with patch.object(user_progress_crud, "get", return_value=PROGRESS_ROWS[0]):
        resp = _client_as(app, ALICE).get("/user-progress/1")
    assert resp.status_code == 200
    assert resp.json()["user_id"] == ALICE


def test_get_other_users_progress_is_403(app: FastAPI) -> None:
    with patch.object(user_progress_crud, "get", return_value=PROGRESS_ROWS[1]):
        resp = _client_as(app, ALICE).get("/user-progress/2")
    assert resp.status_code == 403


def test_missing_progress_is_404(app: FastAPI) -> None:
    with patch.object(user_progress_crud, "get", return_value=None):
        resp = _client_as(app, ALICE).get("/user-progress/999")
    assert resp.status_code == 404


def test_create_own_progress(app: FastAPI) -> None:
    with patch.object(user_progress_crud, "create", return_value=_progress(4, ALICE)) as create:
        resp = _client_as(app, ALICE).post("/user-progress", json={"user_id": ALICE, "lesson_id": 1})
    assert resp.status_code == 200
    create.assert_called_once()


def test_create_progress_for_another_user_is_403(app: FastAPI) -> None:
    with patch.object(user_progress_crud, "create") as create:
        resp = _client_as(app, ALICE).post("/user-progress", json={"user_id": BOB, "lesson_id": 1})
    assert resp.status_code == 403
    create.assert_not_called()


def test_update_own_progress(app: FastAPI) -> None:
    with patch.object(user_progress_crud, "get", return_value=PROGRESS_ROWS[0]), \
         patch.object(user_progress_crud, "update", return_value=PROGRESS_ROWS[0]) as update:
        resp = _client_as(app, ALICE).patch("/user-progress/1", json={"is_completed": True})
    assert resp.status_code == 200
    update.assert_called_once()


def test_update_other_users_progress_is_403(app: FastAPI) -> None:
    with patch.object(user_progress_crud, "get", return_value=PROGRESS_ROWS[1]), \
         patch.object(user_progress_crud, "update") as update:
        resp = _client_as(app, ALICE).patch("/user-progress/2", json={"is_completed": True})
    assert resp.status_code == 403
    update.assert_not_called()


def test_reassigning_own_progress_to_another_user_is_403(app: FastAPI) -> None:
    with patch.object(user_progress_crud, "get", return_value=PROGRESS_ROWS[0]), \
         patch.object(user_progress_crud, "update") as update:
        resp = _client_as(app, ALICE).patch("/user-progress/1", json={"user_id": BOB})
    assert resp.status_code == 403
    update.assert_not_called()


def test_delete_other_users_progress_is_403(app: FastAPI) -> None:
    with patch.object(user_progress_crud, "get", return_value=PROGRESS_ROWS[1]), \
         patch.object(user_progress_crud, "delete") as delete:
        resp = _client_as(app, ALICE).delete("/user-progress/2")
    assert resp.status_code == 403
    delete.assert_not_called()


# ---------------------------------------------------------------------------
# /users ownership (matched on the token's email claim)
# ---------------------------------------------------------------------------

def test_list_users_returns_only_own_record(app: FastAPI) -> None:
    resp = _client_as(app, ALICE, "Alice@Example.com").get("/users")
    assert resp.status_code == 200
    assert [u["id"] for u in resp.json()] == [10]


def test_list_users_without_email_claim_is_empty(app: FastAPI) -> None:
    resp = _client_as(app, ALICE).get("/users")
    assert resp.status_code == 200
    assert resp.json() == []


def test_admin_lists_all_users(app: FastAPI) -> None:
    resp = _client_as(app, ADMIN).get("/users")
    assert {u["id"] for u in resp.json()} == {10, 11}


def test_get_own_user(app: FastAPI) -> None:
    with patch.object(user_crud, "get", return_value=USER_ROWS[0]):
        resp = _client_as(app, ALICE, "alice@example.com").get("/users/10")
    assert resp.status_code == 200


def test_get_other_user_is_403(app: FastAPI) -> None:
    with patch.object(user_crud, "get", return_value=USER_ROWS[1]):
        resp = _client_as(app, ALICE, "alice@example.com").get("/users/11")
    assert resp.status_code == 403


def test_update_other_user_is_403(app: FastAPI) -> None:
    with patch.object(user_crud, "get", return_value=USER_ROWS[1]), \
         patch.object(user_crud, "update") as update:
        resp = _client_as(app, ALICE, "alice@example.com").patch("/users/11", json={"display_name": "x"})
    assert resp.status_code == 403
    update.assert_not_called()


def test_user_cannot_change_own_role(app: FastAPI) -> None:
    with patch.object(user_crud, "get", return_value=USER_ROWS[0]), \
         patch.object(user_crud, "update") as update:
        resp = _client_as(app, ALICE, "alice@example.com").patch("/users/10", json={"role": "admin"})
    assert resp.status_code == 403
    update.assert_not_called()


def test_user_updates_own_display_name(app: FastAPI) -> None:
    with patch.object(user_crud, "get", return_value=USER_ROWS[0]), \
         patch.object(user_crud, "update", return_value=USER_ROWS[0]) as update:
        resp = _client_as(app, ALICE, "alice@example.com").patch("/users/10", json={"display_name": "A"})
    assert resp.status_code == 200
    update.assert_called_once()


def test_non_admin_cannot_create_user(app: FastAPI) -> None:
    with patch.object(user_crud, "create") as create:
        resp = _client_as(app, ALICE, "alice@example.com").post("/users", json={"email": "alice@example.com"})
    assert resp.status_code == 403
    create.assert_not_called()


# ---------------------------------------------------------------------------
# Shared content: reads for any signed-in user, writes for admins only
# ---------------------------------------------------------------------------

def test_signed_in_user_can_read_content(app: FastAPI) -> None:
    tree = SimpleNamespace(id=1, title="T", summary=None, tags=None, skill_level=None,
                           meta=None, created_at=None, updated_at=None)
    with patch.object(hikmah_tree_crud, "get", return_value=tree), \
         patch.object(hikmah_trees_router.lesson_translation_service, "apply_translations"):
        resp = _client_as(app, ALICE).get("/hikmah-trees/1")
    assert resp.status_code == 200
    assert resp.json()["title"] == "T"


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/lessons", {"title": "x"}),
        ("PATCH", "/lessons/1", {"title": "x"}),
        ("DELETE", "/lessons/1", None),
        ("POST", "/lesson-content", {"lesson_id": 1}),
        ("PATCH", "/lesson-content/1", {"title": "x"}),
        ("DELETE", "/lesson-content/1", None),
        ("POST", "/hikmah-trees", {"title": "x"}),
        ("PATCH", "/hikmah-trees/1", {"title": "x"}),
        ("DELETE", "/hikmah-trees/1", None),
    ],
)
def test_non_admin_content_write_is_403(app: FastAPI, method: str, path: str, body: Any) -> None:
    with patch.object(lesson_crud, "delete") as lesson_delete, \
         patch.object(hikmah_tree_crud, "delete") as tree_delete:
        resp = _client_as(app, ALICE).request(method, path, json=body)
    assert resp.status_code == 403, resp.text
    lesson_delete.assert_not_called()
    tree_delete.assert_not_called()


def test_no_admins_configured_blocks_everyone(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ADMIN_USER_IDS", raising=False)
    resp = _client_as(app, ADMIN).delete("/lessons/1")
    assert resp.status_code == 403


def test_admin_can_delete_content(app: FastAPI) -> None:
    lesson = SimpleNamespace(id=1)
    with patch.object(lesson_crud, "get", return_value=lesson), \
         patch.object(lesson_crud, "delete") as delete:
        resp = _client_as(app, ADMIN).delete("/lessons/1")
    assert resp.status_code == 204
    delete.assert_called_once()


def test_admin_write_on_missing_content_is_404(app: FastAPI) -> None:
    with patch.object(hikmah_tree_crud, "get", return_value=None):
        resp = _client_as(app, ADMIN).delete("/hikmah-trees/999")
    assert resp.status_code == 404
