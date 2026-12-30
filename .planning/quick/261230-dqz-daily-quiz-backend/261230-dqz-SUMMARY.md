---
phase: 261230-dqz
plan: 01
status: complete
---

# Quick Task 261230-dqz: Daily quiz backend, summary

Built to the plan with no deviations from the locked decisions. The shared dev database was
migrated and seeded on 2026-12-30 (dates through 2027-01-26). Not deployed; production is untouched.

## Evidence (2026-12-30)

- `tests/db/test_daily_quiz_db.py` on a throwaway Postgres 14: 17 passed.
- Default suite without the three timing files: 1093 passed, 1 skipped. Timing files: 8 passed,
  5 failed; these are the known wall-clock tests, whose stubs miss the intent classifier.
- Live server on a throwaway database: date window, 409, 422, final first answer under 8
  simultaneous requests, streak over two dates, all six languages.
- Every Arabic Quran quotation matches the verse text from Quran.com. All six translations
  were reviewed against the English; no native speaker has reviewed them.

## Before deploying to production

Full steps: README "Updating the Backend" and `documentation/DEPLOYMENT.md` (rewritten for the Hetzner server; it described an old AWS setup).

1. `alembic upgrade head`, before the new code starts: `DELETE /account/me` needs the table.
2. `python scripts/seed_daily_quiz.py`, check the host and the plan, then `--apply`.
3. Re-run the seed within 28 days. Dates past the schedule get a random question.

## Open points

- Not tested: the full migration chain (no pgvector locally).
- `source` is sent before the user answers and can hint at the answer. The app shows it only
  afterwards.
- English wording to review: `shortest-surah` (two other options also have three verses),
  "Al-Imran" (usually "Aal Imran"), `people-overturned` (the towns were), and the cited verses
  for `surah-without-bismillah` and `first-word-revealed`.
- "Guardian" in `verse-of-wilayah` is "gardien" in French and "Schutzherr" in German; both are
  weaker than the Shia sense of wali.
