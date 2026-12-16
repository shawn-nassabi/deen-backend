"""
One-off ops tool: copy `lesson_translations` rows from the dev DB (source) to the
prod DB (target) (DEE-69), so prod does not have to re-run the claude-CLI batch job
for content that is identical in both databases.

A dev row is only copied when the prod source text it was translated from is
byte-identical to dev's: for every dev row the script looks up prod's live English
text for (entity_type, entity_id, field), hashes it exactly like
`scripts/translate_lessons.py` does (`core.utils.source_text_hash`: sha256 hex of the
UTF-8 text, no normalisation) and compares it to the dev row's `source_hash`.

Buckets (one per dev row):
    inserted / would_insert   hash matches, prod has no translation row yet
    updated / would_update    hash matches, prod row is stale (different/NULL source_hash)
    already_current           prod row already has the same source_hash -> nothing to do
    target_reviewed           prod row is stale but human-reviewed (reviewed_at set or
                              source != 'mt') -> never overwritten
    missing_in_target         prod has no such lesson/page/question/choice/tree
    source_text_differs       prod's English text differs from what dev translated
    source_hash_missing       dev row has no source_hash -> can't verify, skipped
    excluded_primer           baseline primer cache rows (prod regenerates on demand)
    unknown_field             field not in translate_lessons.ENTITY_FIELD_MAP

Copied rows keep dev's translated_text, source, translated_at, model, reviewed_at and
source_hash. Rows skipped as missing_in_target / source_text_differs can be filled
afterwards by running `scripts/translate_lessons.py` against prod.

Connections:
    source  the app's DB config (db/config.py -> DB_HOST/DB_USER/..., i.e. dev)
    target  a SQLAlchemy/libpq URL in the env var PROD_DATABASE_URL
            (or the var named by --target-url-env). Non-local hosts default to
            sslmode=require unless the URL sets sslmode itself.
Neither URL nor password is ever printed or logged -- only host and database name.

Safety:
    - Dry run is the default. Writing needs --apply AND a typed "yes" (or --yes).
    - All writes happen in ONE transaction on the target; the source is only read
      (inside READ ONLY transactions).
    - Refuses to run when source and target resolve to the same database.
    - Fails with a clear message if the target lacks `lesson_translations` (run
      `alembic upgrade head` on prod first).
    - Never overwrites a human-reviewed prod row (also enforced in the upsert's
      ON CONFLICT ... WHERE clause).

Usage:
    export PROD_DATABASE_URL='postgresql://USER:PASS@HOST:5432/postgres'
    python scripts/sync_lesson_translations.py                                # dry run, all types x all languages
    python scripts/sync_lesson_translations.py --languages urdu,farsi --entity-type lesson,hikmah_tree
    python scripts/sync_lesson_translations.py --show-skipped 100 --output sync_report.csv
    python scripts/sync_lesson_translations.py --apply                        # prompts for "yes"
    python scripts/sync_lesson_translations.py --apply --yes                  # non-interactive
    python scripts/sync_lesson_translations.py --target-url-env STAGING_DATABASE_URL
"""
from __future__ import annotations

import argparse
import csv
import logging
import os
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from sqlalchemy import and_, create_engine, inspect, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection, Engine, URL, make_url

from core.languages import TRANSLATION_LANGUAGES
from core.utils import source_text_hash
from db.models.lesson_translations import LessonTranslation
from scripts.translate_lessons import ENTITY_FIELD_MAP, ENTITY_TYPE_CHOICES

logger = logging.getLogger("sync_lesson_translations")

DEFAULT_TARGET_URL_ENV = "PROD_DATABASE_URL"
DEFAULT_SHOW_SKIPPED = 20
ID_CHUNK_SIZE = 1000
WRITE_CHUNK_SIZE = 500

# Baseline primer cache rows (services/primer_translation_service.py) -- prod
# regenerates these on demand, so they are never copied.
PRIMER_FIELDS = frozenset({"baseline_primer_bullets", "baseline_primer_glossary"})

# Buckets
B_INSERT = "insert"
B_UPDATE = "update"
B_CURRENT = "already_current"
B_REVIEWED = "target_reviewed"
B_MISSING = "missing_in_target"
B_DIFFERS = "source_text_differs"
B_NO_HASH = "source_hash_missing"
B_PRIMER = "excluded_primer"
B_UNKNOWN = "unknown_field"
WRITE_BUCKETS = frozenset({B_INSERT, B_UPDATE})
SKIP_LIST_BUCKETS = (B_MISSING, B_DIFFERS)
BUCKET_ORDER = (
    B_INSERT, B_UPDATE, B_CURRENT, B_REVIEWED, B_MISSING, B_DIFFERS, B_NO_HASH, B_PRIMER, B_UNKNOWN,
)

_TABLE = LessonTranslation.__table__
_PK_COLS = ("entity_type", "entity_id", "field", "language")
_COPY_COLS = (
    "entity_type", "entity_id", "field", "language", "translated_text", "source",
    "translated_at", "model", "reviewed_at", "source_hash",
)
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", ""})

Key = tuple[str, int, str, str]


class SyncError(RuntimeError):
    """A precondition failed; the message is safe to show (no secrets)."""


@dataclass(frozen=True)
class SourceRow:
    entity_type: str
    entity_id: int
    field: str
    language: str
    translated_text: str
    source: str
    translated_at: Optional[datetime]
    model: str
    reviewed_at: Optional[datetime]
    source_hash: Optional[str]

    @property
    def key(self) -> Key:
        return (self.entity_type, self.entity_id, self.field, self.language)

    def as_values(self) -> dict:
        return {col: getattr(self, col) for col in _COPY_COLS}


@dataclass(frozen=True)
class TargetRow:
    source_hash: Optional[str]
    source: Optional[str]
    reviewed_at: Optional[datetime]

    @property
    def is_reviewed(self) -> bool:
        return self.reviewed_at is not None or (self.source or "mt") != "mt"


@dataclass(frozen=True)
class Decision:
    row: SourceRow
    bucket: str


# ------------------------------------------------------------------ #
# Pure logic
# ------------------------------------------------------------------ #

def classify_field(entity_type: str, field: str) -> Optional[str]:
    """Return a skip bucket if (entity_type, field) is not a syncable surface, else None."""
    if field in PRIMER_FIELDS:
        return B_PRIMER
    spec = ENTITY_FIELD_MAP.get(entity_type)
    if spec is None or field not in spec[1]:
        return B_UNKNOWN
    return None


def decide(
    row: SourceRow,
    target_text: Optional[str],
    target_entity_exists: bool,
    target_row: Optional[TargetRow],
) -> str:
    """Decide what to do with one dev row given prod's state. Pure function.

    `target_text` is prod's live English text for the row's field (None/"" if NULL);
    `target_row` is prod's existing translation row for the same key, if any."""
    skip = classify_field(row.entity_type, row.field)
    if skip:
        return skip
    if not row.source_hash:
        return B_NO_HASH
    if not target_entity_exists:
        return B_MISSING
    if source_text_hash(target_text or "") != row.source_hash:
        return B_DIFFERS
    if target_row is None:
        return B_INSERT
    if target_row.source_hash == row.source_hash:
        return B_CURRENT
    if target_row.is_reviewed:
        return B_REVIEWED
    return B_UPDATE


def plan_sync(
    source_rows: Iterable[SourceRow],
    target_texts: dict[tuple[str, int], dict[str, Optional[str]]],
    target_rows: dict[Key, TargetRow],
) -> list[Decision]:
    """Decide every source row. `target_texts` maps (entity_type, entity_id) of every
    prod entity that exists to its {field: text}."""
    decisions: list[Decision] = []
    for row in source_rows:
        fields = target_texts.get((row.entity_type, row.entity_id))
        decisions.append(
            Decision(
                row=row,
                bucket=decide(
                    row,
                    target_text=(fields or {}).get(row.field),
                    target_entity_exists=fields is not None,
                    target_row=target_rows.get(row.key),
                ),
            )
        )
    return decisions


def summarize(decisions: Iterable[Decision]) -> Counter:
    """Counts keyed by (entity_type, language, bucket)."""
    return Counter((d.row.entity_type, d.row.language, d.bucket) for d in decisions)


# ------------------------------------------------------------------ #
# Connection identity / guards
# ------------------------------------------------------------------ #

def normalize_url(raw: str) -> URL:
    """Parse a libpq/SQLAlchemy URL and force the sync psycopg2 driver."""
    raw = raw.strip()
    if raw.startswith("postgres://"):
        raw = "postgresql://" + raw[len("postgres://"):]
    try:
        url = make_url(raw)
    except Exception:
        # Never echo the raw string: it contains the password.
        raise SyncError("target URL could not be parsed (expected postgresql://user:pass@host:port/db)") from None
    if not url.drivername.startswith("postgresql"):
        raise SyncError(f"target URL must be a PostgreSQL URL (got driver {url.drivername!r})")
    return url.set(drivername="postgresql+psycopg2")


def db_identity(url: URL) -> tuple:
    """What makes two URLs the same database. Supabase's shared pooler hosts serve
    many projects on the same host/port/dbname and encode the project in the
    username (postgres.<project_ref>), so the username is part of the identity there."""
    host = (url.host or "localhost").lower()
    if host in {"127.0.0.1", "::1"}:
        host = "localhost"
    ident: tuple = (host, int(url.port or 5432), url.database or "")
    if "pooler.supabase.com" in host:
        ident += ((url.username or "").lower(),)
    return ident


def describe(url: URL) -> str:
    """Safe display string: host + db name only."""
    return f"{url.host or 'localhost'}/{url.database or ''}"


def assert_distinct(source_url: URL, target_url: URL) -> None:
    if db_identity(source_url) == db_identity(target_url):
        raise SyncError(
            f"source and target resolve to the same database ({describe(target_url)}); refusing"
        )


def check_target_schema(conn: Connection) -> None:
    """Fail clearly if the target has not been migrated."""
    insp = inspect(conn)
    if not insp.has_table("lesson_translations"):
        raise SyncError(
            "target database has no `lesson_translations` table -- run `alembic upgrade head` "
            "against prod first, then re-run this script"
        )
    cols = {c["name"] for c in insp.get_columns("lesson_translations")}
    missing = [c for c in _COPY_COLS if c not in cols]
    if missing:
        raise SyncError(
            f"target `lesson_translations` lacks column(s) {missing} -- run `alembic upgrade head` "
            "against prod first"
        )
    for entity_type in ENTITY_FIELD_MAP:
        table = ENTITY_FIELD_MAP[entity_type][0].__tablename__
        if not insp.has_table(table):
            raise SyncError(f"target database has no `{table}` table -- run `alembic upgrade head`")


# ------------------------------------------------------------------ #
# DB I/O (bulk reads, single-transaction write)
# ------------------------------------------------------------------ #

def _chunks(seq: Sequence, size: int) -> Iterable[Sequence]:
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def load_source_rows(conn: Connection, entity_types: list[str], languages: list[str]) -> list[SourceRow]:
    stmt = (
        select(*[_TABLE.c[c] for c in _COPY_COLS])
        .where(_TABLE.c.entity_type.in_(entity_types), _TABLE.c.language.in_(languages))
        .order_by(*[_TABLE.c[c] for c in _PK_COLS])
    )
    return [SourceRow(**dict(r._mapping)) for r in conn.execute(stmt)]


def load_target_texts(
    conn: Connection, entity_type: str, ids: list[int]
) -> dict[tuple[str, int], dict[str, Optional[str]]]:
    model_cls, fields = ENTITY_FIELD_MAP[entity_type]
    table = model_cls.__table__
    out: dict[tuple[str, int], dict[str, Optional[str]]] = {}
    for chunk in _chunks(sorted(set(ids)), ID_CHUNK_SIZE):
        stmt = select(table.c.id, *[table.c[f] for f in fields]).where(table.c.id.in_(chunk))
        for r in conn.execute(stmt):
            m = r._mapping
            out[(entity_type, m["id"])] = {f: m[f] for f in fields}
    return out


def load_target_rows(
    conn: Connection, entity_type: str, ids: list[int], languages: list[str]
) -> dict[Key, TargetRow]:
    out: dict[Key, TargetRow] = {}
    for chunk in _chunks(sorted(set(ids)), ID_CHUNK_SIZE):
        stmt = select(
            *[_TABLE.c[c] for c in _PK_COLS], _TABLE.c.source_hash, _TABLE.c.source, _TABLE.c.reviewed_at
        ).where(
            _TABLE.c.entity_type == entity_type,
            _TABLE.c.entity_id.in_(chunk),
            _TABLE.c.language.in_(languages),
        )
        for r in conn.execute(stmt):
            m = r._mapping
            out[tuple(m[c] for c in _PK_COLS)] = TargetRow(m["source_hash"], m["source"], m["reviewed_at"])
    return out


def build_upsert(values: list[dict]):
    """INSERT ... ON CONFLICT (pk) DO UPDATE, but never over a human-reviewed row."""
    stmt = pg_insert(_TABLE).values(values)
    return stmt.on_conflict_do_update(
        index_elements=list(_PK_COLS),
        set_={c: stmt.excluded[c] for c in _COPY_COLS if c not in _PK_COLS},
        where=and_(_TABLE.c.reviewed_at.is_(None), _TABLE.c.source == "mt"),
    )


def apply_plan(target_engine: Engine, decisions: list[Decision]) -> int:
    """Write every insert/update decision in ONE transaction. Returns rows affected."""
    values = [d.row.as_values() for d in decisions if d.bucket in WRITE_BUCKETS]
    if not values:
        return 0
    affected = 0
    with target_engine.begin() as conn:  # commits on success, rolls back on any error
        for chunk in _chunks(values, WRITE_CHUNK_SIZE):
            result = conn.execute(build_upsert(list(chunk)))
            affected += max(result.rowcount or 0, 0)
    return affected


# ------------------------------------------------------------------ #
# Report
# ------------------------------------------------------------------ #

def _bucket_label(bucket: str, applied: bool) -> str:
    if bucket == B_INSERT:
        return "inserted" if applied else "would_insert"
    if bucket == B_UPDATE:
        return "updated" if applied else "would_update"
    return bucket


def render_report(decisions: list[Decision], *, applied: bool, show_skipped: int) -> str:
    counts = summarize(decisions)
    buckets = [b for b in BUCKET_ORDER if any(k[2] == b for k in counts)]
    labels = [_bucket_label(b, applied) for b in buckets]
    pairs = sorted({(et, lang) for et, lang, _ in counts})
    widths = [max(len(lbl), 5) for lbl in labels]
    lines = [
        f"{'entity_type':<15} {'language':<14} " + " ".join(f"{lbl:>{w}}" for lbl, w in zip(labels, widths)),
    ]
    lines.append("-" * len(lines[0]))
    for et, lang in pairs:
        lines.append(
            f"{et:<15} {lang:<14} "
            + " ".join(f"{counts.get((et, lang, b), 0):>{w}}" for b, w in zip(buckets, widths))
        )
    lines.append("-" * len(lines[0]))
    totals = Counter()
    for (_, _, b), n in counts.items():
        totals[b] += n
    lines.append(
        f"{'TOTAL':<15} {'':<14} " + " ".join(f"{totals.get(b, 0):>{w}}" for b, w in zip(buckets, widths))
    )
    lines.append(f"{len(decisions)} source row(s) considered")

    for bucket in SKIP_LIST_BUCKETS:
        skipped = [d.row for d in decisions if d.bucket == bucket]
        if not skipped:
            continue
        lines.append("")
        lines.append(f"{bucket}: {len(skipped)} row(s)" + (" (showing first %d)" % show_skipped if len(skipped) > show_skipped else ""))
        for r in skipped[:show_skipped]:
            lines.append(f"  {r.entity_type} {r.entity_id} {r.field} {r.language}")
    return "\n".join(lines)


def write_csv(decisions: list[Decision], path: str, *, applied: bool) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["entity_type", "entity_id", "field", "language", "bucket"])
        for d in decisions:
            r = d.row
            writer.writerow([r.entity_type, r.entity_id, r.field, r.language, _bucket_label(d.bucket, applied)])


# ------------------------------------------------------------------ #
# CLI
# ------------------------------------------------------------------ #

def _split_list(values: Optional[list[str]]) -> list[str]:
    out: list[str] = []
    for v in values or []:
        out.extend(p.strip().lower() for p in v.split(",") if p.strip())
    return out


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Copy lesson_translations rows from dev (source) to prod (target). Dry run by default."
    )
    p.add_argument("--languages", action="append", help="Comma list / repeatable (default: all 6)")
    p.add_argument(
        "--entity-type", action="append", dest="entity_types",
        help=f"Comma list / repeatable, from {ENTITY_TYPE_CHOICES} (default: all)",
    )
    p.add_argument("--limit", type=int, default=None, help="Cap the number of syncable source rows considered")
    p.add_argument("--apply", action="store_true", help="Actually write to the target (asks for confirmation)")
    p.add_argument("--yes", action="store_true", help="With --apply: skip the interactive confirmation")
    p.add_argument(
        "--target-url-env", default=DEFAULT_TARGET_URL_ENV,
        help=f"Env var holding the target DB URL (default: {DEFAULT_TARGET_URL_ENV})",
    )
    p.add_argument("--show-skipped", type=int, default=DEFAULT_SHOW_SKIPPED,
                   help=f"Max missing/differs keys to list per bucket (default: {DEFAULT_SHOW_SKIPPED})")
    p.add_argument("--output", default=None, help="Write a per-row CSV report to this path")
    args = p.parse_args(argv)

    args.languages = _split_list(args.languages) or list(TRANSLATION_LANGUAGES)
    bad = [lang for lang in args.languages if lang not in TRANSLATION_LANGUAGES]
    if bad:
        p.error(f"unknown language(s) {bad}; choose from {list(TRANSLATION_LANGUAGES)}")
    args.entity_types = _split_list(args.entity_types) or list(ENTITY_TYPE_CHOICES)
    bad = [et for et in args.entity_types if et not in ENTITY_TYPE_CHOICES]
    if bad:
        p.error(f"unknown entity type(s) {bad}; choose from {ENTITY_TYPE_CHOICES}")
    if args.yes and not args.apply:
        p.error("--yes only makes sense with --apply")
    if args.limit is not None and args.limit < 0:
        p.error("--limit must be >= 0")
    return args


def _confirm(prompt: str, *, assume_yes: bool, input_fn: Callable[[str], str]) -> bool:
    if assume_yes:
        return True
    try:
        return input_fn(f"{prompt} Type 'yes' to proceed: ").strip().lower() == "yes"
    except EOFError:
        return False


def run(
    args: argparse.Namespace,
    *,
    source_engine: Engine,
    target_engine: Engine,
    input_fn: Callable[[str], str] = input,
) -> list[Decision]:
    """Plan (and with --apply, perform) the sync. Returns the decisions."""
    with target_engine.connect() as tconn:
        check_target_schema(tconn)

    with source_engine.connect() as sconn:
        sconn.exec_driver_sql("SET TRANSACTION READ ONLY")
        all_rows = load_source_rows(sconn, args.entity_types, args.languages)
    logger.info("Loaded %d source row(s)", len(all_rows))

    pre_skipped: list[Decision] = []
    candidates: list[SourceRow] = []
    for row in all_rows:
        skip = classify_field(row.entity_type, row.field)
        if skip:
            pre_skipped.append(Decision(row, skip))
        else:
            candidates.append(row)
    if args.limit is not None:
        candidates = candidates[: args.limit]

    target_texts: dict[tuple[str, int], dict[str, Optional[str]]] = {}
    target_rows: dict[Key, TargetRow] = {}
    with target_engine.connect() as tconn:
        tconn.exec_driver_sql("SET TRANSACTION READ ONLY")
        for entity_type in args.entity_types:
            ids = [r.entity_id for r in candidates if r.entity_type == entity_type]
            if not ids:
                continue
            target_texts.update(load_target_texts(tconn, entity_type, ids))
            target_rows.update(load_target_rows(tconn, entity_type, ids, args.languages))

    decisions = pre_skipped + plan_sync(candidates, target_texts, target_rows)
    to_write = sum(1 for d in decisions if d.bucket in WRITE_BUCKETS)

    applied = False
    if args.apply and to_write:
        print(render_report(decisions, applied=False, show_skipped=args.show_skipped))
        print()
        target_desc = describe(target_engine.url)
        if _confirm(
            f"About to write {to_write} row(s) to lesson_translations on {target_desc}.",
            assume_yes=args.yes, input_fn=input_fn,
        ):
            affected = apply_plan(target_engine, decisions)
            applied = True
            logger.info("Committed: %d row(s) affected on %s", affected, target_desc)
        else:
            logger.warning("Aborted: nothing written")
    elif args.apply:
        logger.info("Nothing to write")
    else:
        logger.info("Dry run: nothing written (pass --apply to write)")

    print(render_report(decisions, applied=applied, show_skipped=args.show_skipped))
    if args.output:
        write_csv(decisions, args.output, applied=applied)
        logger.info("Wrote %s", args.output)
    return decisions


def _source_url() -> URL:
    from db.config import settings

    return URL.create(
        drivername="postgresql+psycopg2",
        username=settings.DB_USER,
        password=settings.DB_PASSWORD,
        host=settings.DB_HOST,
        port=settings.DB_PORT,
        database=settings.DB_NAME,
    )


def build_target_engine(url: URL) -> Engine:
    connect_args = {}
    if "sslmode" not in url.query and (url.host or "").lower() not in _LOCAL_HOSTS:
        connect_args["sslmode"] = "require"
    return create_engine(url, future=True, pool_pre_ping=True, connect_args=connect_args)


def main(argv: Optional[list[str]] = None) -> int:
    from core.logging_config import setup_logging

    setup_logging()
    args = parse_args(argv)
    raw = os.environ.get(args.target_url_env)
    if not raw:
        logger.error("Env var %s is not set (target DB URL)", args.target_url_env)
        return 2
    try:
        target_url = normalize_url(raw)
        source_url = _source_url()
        assert_distinct(source_url, target_url)
        logger.info("Source: %s  ->  Target: %s", describe(source_url), describe(target_url))

        from db.session import engine as source_engine

        target_engine = build_target_engine(target_url)
        try:
            run(args, source_engine=source_engine, target_engine=target_engine)
        finally:
            target_engine.dispose()
    except SyncError as exc:
        logger.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
