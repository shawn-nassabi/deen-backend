---
phase: 261230-dqz
plan: 01
type: quick
autonomous: true
---

# Quick Task 261230-dqz: Daily quiz backend

## Goal

The backend serves the mobile app's question of the day: questions, a date per
question, translations, answers and streaks. The app is built against the API below.

Product rules from Shawn: the backend allocates a date per question; "today" is the
user's device-local date; translations are stored on the backend; streaks are served by
the backend; an offline device cannot answer. The 12 pm reminder and offline blocking
are done in the app.

## API (auth required; user comes from the token, never from the request)

`GET /daily-quiz/today?local_date=YYYY-MM-DD&language=arabic` -> 200

    {"quiz_date": "2026-12-31", "question_id": 12, "question": "...",
     "options": [{"letter": "A", "text": "..."}, ... 4],
     "source": "Quran 26:63", "answer": null,
     "streak": {"count": 3, "answered_today": false}}

Once answered, `answer` is
`{"selected": "B", "correct": "C", "is_correct": false, "explanation": "..."}`.
The correct letter and the explanation never appear in any response before that.

`POST /daily-quiz/answer` body `{"local_date", "question_id", "selected", "language"}`
-> 200, same shape with `answer` filled in and `streak` updated.

- The first answer for a date is final; repeating the POST returns the stored result with
  200 and changes nothing, also under concurrent requests.
- 409 if `question_id` is not the question scheduled for `local_date`.
- Both: 422 unless `local_date` is currently that date somewhere (UTC-12 to UTC+14).
- `language`: `core.languages.AppLanguage`, default english, unknown -> 422.
- 503 if a date has no question and there are no active questions (not seeded).

## Decisions (locked)

- **Tables** (one migration after `primers_language_001`, models in `db/models/`):
  - `daily_quiz_questions`: id, `key` (unique, for idempotent seeding), question,
    option_a..option_d, correct_letter (CHECK A-D), explanation, source, is_active,
    created_at, updated_at.
  - `daily_quiz_schedule`: quiz_date DATE primary key, question_id FK (RESTRICT), created_at.
  - `daily_quiz_translations`: PK (question_id, language); question, option_a..option_d and
    explanation all nullable. English fallback is per field (NULL or blank -> English).
  - `daily_quiz_answers`: id, user_id String(128), quiz_date, question_id FK, selected_letter
    (CHECK), is_correct, answered_at; UNIQUE (user_id, quiz_date).
  - Enable row level security with no policies on all four, so the answers can only
    be read through the backend. It connects as the table owner, which bypasses RLS.
- **Schedule**: a date's question never changes once allocated, even if the question is later
  deactivated. The seed script allocates dates ahead, least recently used active question
  first. If a requested date has none, the API picks a random active question (Shawn's rule)
  and saves it as that date's row with ON CONFLICT DO NOTHING, then reads the row back, so
  simultaneous first requests agree. The random pick avoids the questions of the day before
  and the day after when another active question exists.
- **Correctness in responses** is computed from the current `correct_letter`, so `correct` and
  `is_correct` never disagree; the stored `is_correct` is the record at answer time.
- **Streak**: consecutive answered dates ending at `local_date`, or at the day before if
  `local_date` is unanswered; otherwise 0. Dates after `local_date` are ignored.
- **Async**: `Depends(get_db_async)`, like the chat router (DEE-45).
- **Account deletion** (`services/account_service.py`) also deletes `daily_quiz_answers`.
- **Content** lives in `scripts/daily_quiz/` (`data/` is excluded from git and the image):
  `questions.json` (list of key, question, options{A-D}, correct, explanation, source,
  optional `active`), and `translations/<language, spaces as _>.json`
  (`{key: {question, options{A-D}, explanation}}`).
- **Seeding**: `scripts/seed_daily_quiz.py`. Dry run by default; `--apply` writes in one
  transaction. Upserts by `key`, so editing the JSON and re-running updates the text.
  Questions missing from the file are reported, never deleted. `--schedule-days N` (default
  28) allocates missing dates from today (UTC); it never changes an allocated date. Prints
  the target host before anything else.

## Hard limits

- Never connect to, migrate or seed the database in `.env`: it is shared. Use a throwaway
  local Postgres. Nothing is pushed or deployed.
- Tests that need Postgres run only when `DAILY_QUIZ_TEST_DATABASE_URL` is set, refuse any
  non-local host, and never fall back to the app's DB settings.

## Verification

- Unit tests in the default suite; Postgres tests in `tests/db/`.
- Migration up, down, up on a throwaway database; seed twice, second run changes nothing.
- Live server against the throwaway database.
