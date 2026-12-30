# Deployment

How the backend gets to production, and what to check around it. The exact commands for a deploy are in the README under [Updating the Backend](../README.md#updating-the-backend-repeatable-steps); this guide covers what to do before, one-off steps, undoing a migration and common problems.

- [How production is set up](#how-production-is-set-up)
- [Before you deploy](#before-you-deploy)
- [Production `.env`](#production-env)
- [One-off steps by migration](#one-off-steps-by-migration)
- [Undoing a migration](#undoing-a-migration)
- [Troubleshooting](#troubleshooting)
- [Dev server workflow](#dev-server-workflow)

## How production is set up

One Hetzner server runs three containers from `docker-compose.yml`:

| Container | What it does |
| --- | --- |
| `deen-caddy` | HTTPS for `api.thedeenfoundation.com`, passes requests to the API |
| `deen-backend` | The FastAPI app (gunicorn, 2 workers) |
| `deen-redis` | Chat history cache, summaries and rate limits. Not a database: it can be emptied at any time |

Postgres and sign-in are in Supabase. Search is Pinecone and the models are Anthropic's.

Production is deployed by hand over SSH. Merging to `main` deploys nothing. Server details and first-time setup are in the [README](../README.md#production-deployment-hetzner).

## Before you deploy

1. **Check `.env` on the server** against [Production `.env`](#production-env). A new release may need a new setting.
2. **See which migrations will run.** After building (step 3 of the deploy), compare:

   ```bash
   docker compose run --rm api alembic current    # what the database has
   docker compose run --rm api alembic heads      # what the new code needs
   ```

   If they differ, look up each new migration in [One-off steps](#one-off-steps-by-migration).
3. **Have a backup** if there are new migrations. Check the latest one in the Supabase dashboard under **Database → Backups**. If the project's plan has none, take one with `pg_dump` first.
4. **Save the feedback file.** `POST /feedback` writes to a file inside the container, and replacing the container deletes it:

   ```bash
   docker cp deen-backend:/app/feedback.csv ~/feedback-$(date +%F).csv
   ```

   An error saying the file was not found means there is nothing to save.

Then follow the [deploy steps](../README.md#updating-the-backend-repeatable-steps).

**Deploy the backend before releasing an app version that needs it.** The app's daily quiz card shows an error, and its noon reminder still fires, while the server lacks the endpoints or the questions.

## Production `.env`

The file is `~/deen-backend/.env` on the server. It must exist before `docker compose build`, because the build reads it. The built image can contain a copy, so never push the image to a registry.

| Setting | Production value |
| --- | --- |
| `ENV` | `production`. **If it is missing, the app runs in development mode and skips sign-in** |
| `ANTHROPIC_API_KEY`, `PINECONE_API_KEY` | Production keys |
| `LARGE_LLM`, `SMALL_LLM` | `claude-sonnet-5-5`, `claude-haiku-5-5` |
| `DEEN_DENSE_INDEX_NAME`, `DEEN_SPARSE_INDEX_NAME`, `QURAN_DENSE_INDEX_NAME` | Pinecone index names |
| `DEEN_FIQH_DENSE_INDEX_NAME`, `DEEN_FIQH_SPARSE_INDEX_NAME` | Pinecone fiqh index names; fiqh questions fail without them |
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` | The production Supabase project, the same one the app signs in to. Tokens from any other project get `403` |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | The production project's session pooler, port `5432`. All five are required, even if `DATABASE_URL` is set |
| `CHAT_RATE_LIMIT_SHORT_WINDOW_SECONDS`, `CHAT_RATE_LIMIT_SHORT_MAX_REQUESTS`, `CHAT_RATE_LIMIT_LONG_WINDOW_SECONDS`, `CHAT_RATE_LIMIT_LONG_MAX_REQUESTS` | All four are required; the app does not start without them |
| `CORS_ALLOW_ORIGINS` | The web origins allowed to call the API, separated by commas |
| `REDIS_KEY_PREFIX` | For example `prod:chat` |
| `ADMIN_USER_IDS` | Ids of the people who manage content. Without it nobody can use the admin endpoints. See [Setting admins](../README.md#setting-admins-admin_user_ids) |
| `SENTRY_ENABLED`, `SENTRY_DSN` | `true` and the DSN, to send errors to Sentry |

`REDIS_URL` is ignored on the server; Compose points the app at `deen-redis`. Every other setting is optional and described in the [README](../README.md#environment-variables).

After changing a value, recreate the container. A plain `restart` keeps the old values:

```bash
docker compose up -d --force-recreate api
```

After **removing** a line, run `docker compose build` first, or the copy in the image is still used.

## One-off steps by migration

`alembic upgrade head` creates tables but does not fill them. If a deploy applies one of these for the first time, do the step beside it:

| Migration | What else to do |
| --- | --- |
| `daily_quiz_001` | Seed the questions **before** starting the new version (step 6 of the deploy). Until then the quiz returns `503`. Starting the new code without this migration also breaks account deletion |
| `lesson_translations_001` | Lessons, quizzes and hikmah trees show in English until they are translated with `scripts/translate_lessons.py`. It needs the `claude` command line tool, so run it from a computer that has it, with `DB_*` pointing at production |
| `embeddings_002` | It empties the embedding tables. Refill them with `docker compose run --rm api python scripts/reembed_pgvector.py` |

Add a row here when a new migration needs a manual step.

## Undoing a migration

Usually you only need to go back to the older code: see [Rollback](../README.md#rollback) and leave the database alone.

Undoing a migration deletes what it created. For example, undoing `daily_quiz_001` **permanently deletes every user's quiz answers and streaks**. If you still need to, take a backup, then downgrade **before** checking out the older code, since only the newer code knows how to undo its own migration:

```bash
cd ~/deen-backend
docker compose run --rm api alembic current                      # confirm where you are
docker compose run --rm api alembic downgrade <REVISION_TO_KEEP>   # e.g. primers_language_001
```

Then follow [Rollback](../README.md#rollback) straight away: the newer code fails without its tables.

## Troubleshooting

| What you see | Likely cause and fix |
| --- | --- |
| `deen-backend` keeps restarting | A required setting is missing. `docker logs --tail=100 deen-backend` names it. Fix `.env`, then `docker compose up -d --force-recreate api` |
| The build fails with "Missing API keys" or "Missing required env var" | `.env` is missing or incomplete; the build reads it |
| `/daily-quiz/today` returns `503` | The questions are not seeded: run step 6 of the deploy |
| `/daily-quiz/today` returns `404` | The old version is still running: run `docker compose up -d` after a successful build |
| Everyone signed in gets `403` | `SUPABASE_URL` is not the project the app signs in to |
| Requests without a token succeed | `ENV` is not `production`. Fix it immediately |
| "relation ... does not exist" in the logs | A migration was skipped: `docker compose run --rm api alembic upgrade head` |
| "Can't locate revision" from Alembic | The code is older than the database. Return to `main`, or skip migrations if you are rolling back |
| `EMAXCONNSESSION` in the logs | Too many database connections. Keep gunicorn at 2 workers; see the connection budget note in the [README](../README.md#redis-on-the-server-dee-34) |
| HTTPS fails after a deploy | `head -1 caddy/Caddyfile` must say `api.thedeenfoundation.com {`. Fix it, then `docker compose restart caddy` and check `docker logs --tail=100 deen-caddy` |
| The build runs out of disk space | `docker image prune -f` removes unused old images |

## Dev server workflow

`.github/workflows/deploy-dev.yml` deploys a chosen branch to the **dev** server, never to production. It only runs when started by hand from the Actions tab.

It overwrites `.env` on the dev server from the repository's GitHub secrets, and a secret that does not exist becomes a blank value. Before running it, create every secret the workflow lists. It does not write the four `CHAT_RATE_LIMIT_*` settings yet, so add those to the workflow too or the app will not start. It also does not seed the daily quiz.

Set the `ENV` secret to `production` even though this is the dev server. With `development`, sign-in is skipped and every caller becomes `dev-user-001`: the app then gets `403` on personalized primers, elaborate, lesson quizzes and progress, and all testers share one daily quiz streak. To check, call `/onboarding/me` without a token: `403` is right.

## See also

- [Database](DATABASE.md)
- [Authentication](AUTHENTICATION.md)
- [API Reference](API_REFERENCE.md)
