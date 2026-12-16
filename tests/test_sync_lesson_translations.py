"""
Unit tests for scripts/sync_lesson_translations.py (DEE-69 dev -> prod sync).

Mock-based, no network/DB: the pure decision logic for every bucket, the same-DB
guard, the missing-table error, dry-run never writing, --apply aborting without a
typed "yes", primer-row exclusion, and hash parity with translate_lessons.
"""
from __future__ import annotations

import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.engine import make_url

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import scripts.sync_lesson_translations as sync
from core.utils import source_text_hash
from scripts.sync_lesson_translations import (
    B_CURRENT,
    B_DIFFERS,
    B_INSERT,
    B_MISSING,
    B_NO_HASH,
    B_PRIMER,
    B_REVIEWED,
    B_UNKNOWN,
    B_UPDATE,
    SourceRow,
    SyncError,
    TargetRow,
    assert_distinct,
    check_target_schema,
    decide,
    plan_sync,
)

EN = "What is tawhid?"
H = source_text_hash(EN)
TS = datetime(2026, 12, 1, tzinfo=timezone.utc)


def _row(entity_type="quiz_question", entity_id=7, field="prompt", language="urdu", source_hash=H, **kw) -> SourceRow:
    base = dict(
        entity_type=entity_type, entity_id=entity_id, field=field, language=language,
        translated_text="ترجمہ", source="mt", translated_at=TS, model="sonnet",
        reviewed_at=None, source_hash=source_hash,
    )
    base.update(kw)
    return SourceRow(**base)


# ------------------------------------------------------------------ #
# Decision logic
# ------------------------------------------------------------------ #

class TestDecide:
    def test_missing_in_target(self):
        assert decide(_row(), target_text=None, target_entity_exists=False, target_row=None) == B_MISSING

    def test_source_text_differs(self):
        assert decide(_row(), "What is Tawhid?", True, None) == B_DIFFERS

    def test_null_target_text_differs(self):
        assert decide(_row(), None, True, None) == B_DIFFERS

    def test_insert_when_no_target_row(self):
        assert decide(_row(), EN, True, None) == B_INSERT

    def test_already_current(self):
        assert decide(_row(), EN, True, TargetRow(H, "mt", None)) == B_CURRENT

    @pytest.mark.parametrize("stale_hash", ["deadbeef", None])
    def test_update_when_stale(self, stale_hash):
        assert decide(_row(), EN, True, TargetRow(stale_hash, "mt", None)) == B_UPDATE

    def test_stale_but_reviewed_at_set(self):
        assert decide(_row(), EN, True, TargetRow("old", "mt", TS)) == B_REVIEWED

    def test_stale_but_human_source(self):
        assert decide(_row(), EN, True, TargetRow(None, "human", None)) == B_REVIEWED

    def test_source_hash_missing(self):
        assert decide(_row(source_hash=None), EN, True, None) == B_NO_HASH

    @pytest.mark.parametrize("field", ["baseline_primer_bullets", "baseline_primer_glossary"])
    def test_primer_rows_excluded(self, field):
        assert decide(_row(entity_type="lesson", field=field), EN, True, None) == B_PRIMER

    def test_unknown_field(self):
        assert decide(_row(field="hint"), EN, True, None) == B_UNKNOWN

    def test_plan_sync_maps_entities_and_rows(self):
        rows = [
            _row(entity_id=1),                       # insert
            _row(entity_id=2),                       # missing
            _row(entity_id=3, language="farsi"),     # current
            _row(entity_id=4, field="explanation", source_hash=source_text_hash("Because.")),  # update
        ]
        texts = {
            ("quiz_question", 1): {"prompt": EN, "explanation": None},
            ("quiz_question", 3): {"prompt": EN, "explanation": None},
            ("quiz_question", 4): {"prompt": EN, "explanation": "Because."},
        }
        target_rows = {
            ("quiz_question", 3, "prompt", "farsi"): TargetRow(H, "mt", None),
            ("quiz_question", 4, "explanation", "urdu"): TargetRow("old", "mt", None),
        }
        buckets = [d.bucket for d in plan_sync(rows, texts, target_rows)]
        assert buckets == [B_INSERT, B_MISSING, B_CURRENT, B_UPDATE]


def test_hash_matches_translate_lessons():
    """The sync compares against the exact helper translate_lessons stores."""
    import scripts.translate_lessons as tl

    assert sync.source_text_hash is tl.source_text_hash
    text = "Tawḥīd — **oneness** of Allah\n"
    import hashlib
    assert source_text_hash(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert sync.ENTITY_FIELD_MAP is tl.ENTITY_FIELD_MAP


# ------------------------------------------------------------------ #
# Guards
# ------------------------------------------------------------------ #

class TestGuards:
    def test_same_db_refused(self):
        a = make_url("postgresql+psycopg2://u:p@db.example.com:5432/app")
        b = make_url("postgresql://other:q@DB.example.com/app")
        with pytest.raises(SyncError, match="same database"):
            assert_distinct(a, b)

    def test_same_db_message_has_no_password(self):
        a = make_url("postgresql://u:secretpw@db.example.com:5432/app")
        with pytest.raises(SyncError) as exc:
            assert_distinct(a, a)
        assert "secretpw" not in str(exc.value)

    def test_different_db_allowed(self):
        assert_distinct(
            make_url("postgresql://u:p@dev.example.com:5432/app"),
            make_url("postgresql://u:p@prod.example.com:5432/app"),
        )

    def test_supabase_pooler_projects_distinguished_by_user(self):
        host = "aws-1-us-east-1.pooler.supabase.com"
        dev = make_url(f"postgresql://postgres.devref:p@{host}:5432/postgres")
        prod = make_url(f"postgresql://postgres.prodref:p@{host}:5432/postgres")
        assert_distinct(dev, prod)
        with pytest.raises(SyncError):
            assert_distinct(dev, make_url(f"postgresql://postgres.devref:x@{host}:5432/postgres"))

    def test_localhost_aliases_equal(self):
        with pytest.raises(SyncError):
            assert_distinct(
                make_url("postgresql://u:p@localhost:5432/x"), make_url("postgresql://u:p@127.0.0.1/x")
            )

    def test_unparseable_url_does_not_leak(self):
        with pytest.raises(SyncError) as exc:
            sync.normalize_url("not a url with secretpw")
        assert "secretpw" not in str(exc.value)

    def test_postgres_scheme_normalized(self):
        assert sync.normalize_url("postgres://u:p@h/d").drivername == "postgresql+psycopg2"

    def test_missing_table_error(self):
        insp = MagicMock()
        insp.has_table.return_value = False
        with patch.object(sync, "inspect", return_value=insp):
            with pytest.raises(SyncError, match="alembic upgrade head"):
                check_target_schema(MagicMock())

    def test_missing_source_hash_column_error(self):
        insp = MagicMock()
        insp.has_table.return_value = True
        insp.get_columns.return_value = [{"name": c} for c in sync._COPY_COLS if c != "source_hash"]
        with patch.object(sync, "inspect", return_value=insp):
            with pytest.raises(SyncError, match="source_hash"):
                check_target_schema(MagicMock())

    def test_main_refuses_same_db_before_connecting(self, monkeypatch):
        url = "postgresql://u:p@same.example.com:5432/app"
        monkeypatch.setenv("PROD_DATABASE_URL", url)
        with patch.object(sync, "_source_url", return_value=make_url(url)), \
             patch.object(sync, "build_target_engine") as build, \
             patch.object(sync, "run") as run:
            assert sync.main([]) == 1
        build.assert_not_called()
        run.assert_not_called()

    def test_main_requires_target_env(self, monkeypatch):
        monkeypatch.delenv("PROD_DATABASE_URL", raising=False)
        assert sync.main([]) == 2


# ------------------------------------------------------------------ #
# CLI flow: dry run / apply
# ------------------------------------------------------------------ #

def _engine():
    eng = MagicMock()
    eng.url = make_url("postgresql://u:p@prod.example.com:5432/app")

    @contextmanager
    def _connect():
        yield MagicMock()

    eng.connect.side_effect = _connect
    return eng


@pytest.fixture
def patched_io():
    """Source has: an insertable row, a primer row, a differs row."""
    rows = [
        _row(entity_id=1),
        _row(entity_type="lesson", entity_id=5, field="baseline_primer_bullets", source_hash="x"),
        _row(entity_id=2),
    ]
    texts = {("quiz_question", 1): {"prompt": EN}, ("quiz_question", 2): {"prompt": "changed"}}
    with patch.object(sync, "check_target_schema"), \
         patch.object(sync, "load_source_rows", return_value=rows), \
         patch.object(sync, "load_target_texts", return_value=texts), \
         patch.object(sync, "load_target_rows", return_value={}), \
         patch.object(sync, "apply_plan", return_value=1) as apply_plan:
        yield apply_plan


def test_dry_run_makes_no_writes(patched_io, capsys):
    target = _engine()
    decisions = sync.run(sync.parse_args([]), source_engine=_engine(), target_engine=target,
                         input_fn=MagicMock(side_effect=AssertionError("no prompt in dry run")))
    patched_io.assert_not_called()
    target.begin.assert_not_called()
    assert sorted(d.bucket for d in decisions) == sorted([B_INSERT, B_PRIMER, B_DIFFERS])
    out = capsys.readouterr().out
    assert "would_insert" in out and "excluded_primer" in out


@pytest.mark.parametrize("answer", ["no", "", "y", "YES please"])
def test_apply_without_yes_aborts_on_non_yes(patched_io, answer):
    prompt = MagicMock(return_value=answer)
    sync.run(sync.parse_args(["--apply"]), source_engine=_engine(), target_engine=_engine(), input_fn=prompt)
    prompt.assert_called_once()
    patched_io.assert_not_called()


def test_apply_with_typed_yes_writes(patched_io):
    sync.run(sync.parse_args(["--apply"]), source_engine=_engine(), target_engine=_engine(),
             input_fn=MagicMock(return_value="yes"))
    patched_io.assert_called_once()
    written = [d for d in patched_io.call_args.args[1] if d.bucket in sync.WRITE_BUCKETS]
    assert [d.row.entity_id for d in written] == [1]


def test_apply_with_yes_flag_skips_prompt(patched_io):
    prompt = MagicMock(side_effect=AssertionError("should not prompt"))
    sync.run(sync.parse_args(["--apply", "--yes"]), source_engine=_engine(), target_engine=_engine(),
             input_fn=prompt)
    patched_io.assert_called_once()


def test_limit_applies_after_primer_exclusion(patched_io):
    decisions = sync.run(sync.parse_args(["--limit", "1"]), source_engine=_engine(), target_engine=_engine())
    assert sorted(d.bucket for d in decisions) == sorted([B_INSERT, B_PRIMER])


def test_csv_output(patched_io, tmp_path):
    out = tmp_path / "r.csv"
    sync.run(sync.parse_args(["--output", str(out)]), source_engine=_engine(), target_engine=_engine())
    text = out.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "entity_type,entity_id,field,language,bucket"
    assert "would_insert" in text and "source_text_differs" in text


# ------------------------------------------------------------------ #
# Arg parsing / upsert shape
# ------------------------------------------------------------------ #

def test_parse_args_comma_and_repeatable():
    args = sync.parse_args(["--entity-type", "lesson,quiz_choice", "--entity-type", "hikmah_tree",
                            "--languages", "Urdu", "--languages", "farsi"])
    assert args.entity_types == ["lesson", "quiz_choice", "hikmah_tree"]
    assert args.languages == ["urdu", "farsi"]
    assert not args.apply


@pytest.mark.parametrize("argv", [["--entity-type", "bogus"], ["--languages", "klingon"], ["--yes"]])
def test_parse_args_rejects(argv):
    with pytest.raises(SystemExit):
        sync.parse_args(argv)


def test_upsert_preserves_dev_columns_and_guards_reviewed():
    from sqlalchemy.dialects import postgresql

    stmt = sync.build_upsert([_row().as_values()])
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT (entity_type, entity_id, field, language) DO UPDATE" in sql
    for col in ("translated_text", "source", "translated_at", "model", "reviewed_at", "source_hash"):
        assert f"{col} = excluded.{col}" in sql
    assert "lesson_translations.reviewed_at IS NULL" in sql
    assert "lesson_translations.source =" in sql


def test_apply_plan_single_transaction():
    eng = MagicMock()
    conn = MagicMock()
    conn.execute.return_value.rowcount = 1
    eng.begin.return_value.__enter__.return_value = conn
    decisions = [sync.Decision(_row(entity_id=i), B_INSERT) for i in range(3)] + \
                [sync.Decision(_row(entity_id=9), B_DIFFERS)]
    assert sync.apply_plan(eng, decisions) == 1
    eng.begin.assert_called_once()
    assert conn.execute.call_count == 1
