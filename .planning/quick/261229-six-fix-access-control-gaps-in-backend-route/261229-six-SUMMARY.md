---
phase: 261229-six
plan: 01
subsystem: auth
status: complete
tags: [auth, jwt, authorization, chat, quiz, memory-admin]
key-files:
  created:
    - tests/test_jwt_claims.py
    - tests/test_access_control.py
  modified:
    - models/JWTBearer.py
    - core/auth.py
    - core/authz.py
    - api/chat.py
    - api/hikmah.py
    - api/memory_admin.py
    - api/primers.py
    - db/routers/user_progress.py
    - tests/test_dee61_effort_level.py
    - tests/test_dee63_app_language.py
    - tests/test_sync_db_pool_deadlock.py
    - README.md
    - .env.example
    - documentation/AUTHENTICATION.md
    - documentation/API_REFERENCE.md
    - documentation/MEMORY_AGENT.md
commits: [ab7c753, 23e176c, c1dcb7e, 557ab8f]
completed: 2026-12-29
---

# Quick Task 261229-six Summary: Fix access-control gaps in backend routes

Tokens are accepted only while valid and only from our Supabase project, quiz authoring
and memory admin need an admin, and every route acts as the token's `sub`.

## What changed

| Task | Commit | Change |
|---|---|---|
| Tokens | ab7c753 | `exp` required and enforced, `nbf` honoured (30 s leeway), `iss` and `aud` required in `core/auth.py`, algorithm pinned to the JWK's `alg` |
| Admin gates | 23e176c | `require_admin` on six quiz authoring routes and the whole `/admin/memory` router |
| Caller identity | c1dcb7e | `forbid_other_user` in `core/authz.py`, used by primers, quiz-submit, elaborate and user-progress; chat history always keyed `{sub}:{session_id}`; no `sub` is a 403 on every chat route |
| Docs | 557ab8f | README, `.env.example`, AUTHENTICATION, API_REFERENCE, one line in MEMORY_AGENT |

## Tests

New tests were run on the unfixed code first:

- `test_jwt_claims.py`: 30 of 53 failed, all because the bad token was accepted. For this
  run the bearer was built without the new `issuer`/`audience` arguments, which did not
  exist yet. The other 23 cover valid tokens and rejections that already worked.
- `test_access_control.py`, admin gates: 27 of 40 failed with 2xx instead of 403.
- `test_access_control.py`, caller identity: 23 of 36 failed: 2xx instead of 403, the raw
  `session_id` reaching the pipeline, or DELETE clearing the raw key as well.

Full suite after the fix: 1032 passed, 5 failed, 1 skipped, 13 deselected. The five are the
known wall-clock concurrency tests (stale stub in `tests/conftest_async_stubs.py`):

- `test_async_concurrency_full.py::test_phase7_p95_beats_phase0_baseline_3x`
- `test_async_concurrency_full.py::test_two_concurrent_streams_interleave_response_chunks`
- `test_async_concurrency_full.py::test_max_gap_between_sse_events_within_one_stream`
- `test_chat_agent_async.py::test_concurrent_ainvoke_does_not_serialise`
- `test_concurrency_baseline.py::test_concurrency_threshold`

## Deviations from Plan

- `test_dee61_effort_level.py` replaced `core.auth` with a stub module, which no longer
  reaches the dependency in `core/authz.py`. It now imports the real module with the JWKS
  request stubbed, like the other suites. Assertions are unchanged.
- A numeric string or boolean `exp`/`nbf` is rejected too; jose alone would coerce it.
- One line added to `documentation/MEMORY_AGENT.md`, which the plan did not name.

## Notes for review

- Set `ADMIN_USER_IDS` before deploying, or quiz authoring and `/admin/memory/*` are closed
  to everyone. `.github/workflows/deploy-dev.yml` now passes it to the dev server from a
  GitHub Actions secret of the same name, which has to be created. See "Setting admins" in
  the README.
- `POST /chat/` and `POST /chat/agentic` now use a scoped key, so history they stored under
  a raw key is no longer read. It expires with `REDIS_TTL_SECONDS`.
- An empty-string `user_id` on `elaborate/stream` is now a 403; only omitting it means
  "no memory notes".
- The learner `GET .../quiz-questions` response still includes `correct_choice_id`.
- `main.py` still builds an unused `auth = JWTBearer(jwks)` without issuer/audience. No route
  uses it; routes must keep using `core.auth.auth`.

## Self-Check: PASSED
