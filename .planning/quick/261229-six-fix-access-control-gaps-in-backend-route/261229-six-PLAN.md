---
phase: 261229-six
plan: 01
type: quick
autonomous: true
files_modified:
  - models/JWTBearer.py
  - core/auth.py
  - core/authz.py
  - api/hikmah.py
  - api/memory_admin.py
  - api/primers.py
  - api/chat.py
  - tests/
  - documentation/
  - README.md
---

# Quick Task 261229-six: Fix access-control gaps in backend routes

## Goal

A signed-in user can only act as themselves, authoring/admin routes need an
admin, and a token is only accepted while it is valid. Found by live API
testing of main at e41126b on 2026-12-29.

## Root causes

| Gap | Where |
|---|---|
| Only the JWT signature is verified; `exp`, `iss`, `aud` are never checked, so an expired token works forever | `models/JWTBearer.py` |
| Quiz authoring routes need only a login, and return the correct answers | `api/hikmah.py` |
| `/admin/memory/*` has no admin check: any signed-in user can read another user's notes | `api/memory_admin.py` |
| `user_id` in the request body is trusted | `api/primers.py` (both personalized routes), `api/hikmah.py` (quiz-submit, elaborate/stream) |
| The caller's raw `session_id` is used as the Redis history key, so `<other_user>:<session>` reaches another user's history | `api/chat.py`: `POST /chat/`, `POST /chat/agentic`, `DELETE /chat/session/{id}`, and the no-`sub` fallback of both streaming routes |

## Decisions (locked)

- Every failure is a 403, like the rest of the API. Never a 401 or 500.
- Reuse `core/authz.py` (`require_admin`, `require_user_id`, `current_user_id`). No new admin mechanism: admins are `ADMIN_USER_IDS`.
- JWT: `exp` is REQUIRED; `iss` must equal `{SUPABASE_URL}/auth/v1` (strip a trailing slash from SUPABASE_URL) and `aud` must contain `authenticated`; both REQUIRED in the production path. Honour `nbf`. 30 s leeway for clock skew. Pin the algorithm to the JWK's own `alg`; never take it from the token header. `JWTBearer(jwks)` must still construct with issuer/audience omitted (existing tests), in which case only those two checks are skipped; `exp` is always enforced. `core/auth.py` always passes both. Verified against the live project: issuer is `{SUPABASE_URL}/auth/v1`, key is ES256.
- python-jose pitfalls: `jwt.decode` ignores a missing claim unless `require_*` is set, and rejects a present `aud` when no audience is given. Non-dict or odd-typed claims must be a 403, not a 500.
- The `ENV=development` bypass (`DevBypassBearer`) is unchanged.
- Quiz: `require_admin` on POST, PUT, PATCH, DELETE, GET `.../quiz-questions/admin` and GET `.../quiz-questions/{question_id}` (it returns the correct answer). `GET .../quiz-questions` and `quiz-submit` stay open to any signed-in user: the app uses them.
- Memory admin: `require_admin` for the whole router, dashboard included. No self-access exception (no client uses it).
- Body `user_id`: stays in the schemas (clients send it). A value that is not the caller is a 403 before any DB/LLM/background work starts; downstream code gets the caller's id, not the client's. For `elaborate/stream`, `user_id` is optional: omitted still means "take no memory notes". Put the shared check in `core/authz.py` and make `db/routers/user_progress.py` use it, keeping its message.
- Chat: a caller without `sub` is a 403 on every chat route. `POST /chat/`, `POST /chat/agentic` use `build_runtime_session_id(user_id, session_id)`; `DELETE /chat/session/{id}` clears only that scoped key, never the raw one. Raise the 403 outside the broad `except Exception` blocks that turn errors into 500s. Input validation (400s) keeps its behaviour.

## Out of scope (do not touch)

Clearing chats not deleting the Postgres rows, `/chat/agentic` not saving turns,
unauthenticated `/feedback`, `/_debug/db`, negative paging, fiqh bugs.

## Tasks (one commit each, `fix: ...` / `docs: ...`)

1. **Tokens**: `models/JWTBearer.py`, `core/auth.py`. Tests sign real ES256 tokens with a throwaway key generated in the test: valid accepted; expired, missing exp, foreign/missing iss, wrong/missing aud, future nbf, tampered payload, unknown kid, `alg: none` and HS256-with-public-key all 403; expiry within leeway accepted.
2. **Admin gates**: quiz authoring and memory admin. Tests: ordinary user 403 on every such route with the service/repo not called; admin passes; empty `ADMIN_USER_IDS` refuses everyone; learner quiz GET and submit still work for an ordinary user.
3. **Caller identity**: primers, quiz-submit, elaborate, chat. Tests: mismatched `user_id` is 403 with nothing invoked; matching id works and is what reaches the service; the session key passed downstream is caller-scoped, including when `session_id` is `<victim>:<session>`; DELETE cannot clear a victim's key.
4. **Docs**: README `ADMIN_USER_IDS` row, `.env.example`, `documentation/AUTHENTICATION.md` and `API_REFERENCE.md` where they describe these routes. State that `/admin/memory/*` now needs `ADMIN_USER_IDS` (for local dev: `dev-user-001`).

Existing tests that override `auth` with `lambda: None` must get real caller
credentials instead; do not weaken their assertions or add a None fallback to
production code.

## Verification

- New tests fail on the unfixed code and pass after.
- `pytest tests -q`: only the known wall-clock concurrency tests may fail (stale stub in `tests/conftest_async_stubs.py`, present on main).
