"""
Write the daily quiz content to the database and give the coming dates a question.

Content lives in scripts/daily_quiz/:
    questions.json                  list of {key, question, options{A-D}, correct, explanation,
                                    source, optional active (default true)}
    translations/<language>.json    {key: {question, options{A-D}, explanation}}, one file per
                                    language, spaces in the language name written as "_"

Every file is validated before the database is touched. A missing language file or an
untranslated question is a warning (the app shows English); anything malformed is an error.

Questions are matched by `key`: edit the JSON and re-run to update the text. Nothing is ever
deleted; to retire a question set "active": false, which keeps the dates it already has.
Dates that already have a question are never changed. A re-run with no edits writes nothing.

Usage:
    python scripts/seed_daily_quiz.py                      # dry run: validate, show what would change
    python scripts/seed_daily_quiz.py --apply              # write, in one transaction
    python scripts/seed_daily_quiz.py --apply --schedule-days 60

The target is the app's database (DB_* settings). Run `alembic upgrade head` first.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Mapping, Optional, Sequence, Tuple

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from psycopg2.errors import UndefinedTable
from pydantic import BaseModel, ConfigDict, StringConstraints, TypeAdapter, ValidationError, model_validator
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from core.languages import TRANSLATION_LANGUAGES
from db.config import settings
from db.models.daily_quiz import DailyQuizQuestion, DailyQuizSchedule, DailyQuizTranslation
from db.session import SessionLocal
from services.daily_quiz_service import ONE_DAY, OPTION_FIELDS, utc_now, without_neighbours

CONTENT_DIR = Path(__file__).parent / "daily_quiz"
DEFAULT_SCHEDULE_DAYS = 28


# --------------------------------------------------------------------------- #
# Content files
# --------------------------------------------------------------------------- #

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ContentError(Exception):
    """The content files are malformed. `problems` has one line per problem."""

    def __init__(self, problems: Sequence[str]):
        super().__init__("\n".join(problems))
        self.problems = list(problems)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Options(_Strict):
    A: NonBlank
    B: NonBlank
    C: NonBlank
    D: NonBlank

    @model_validator(mode="after")
    def _distinct(self) -> "Options":
        if len({self.A, self.B, self.C, self.D}) < 4:
            raise ValueError("two options have the same text")
        return self


class TranslationContent(_Strict):
    question: NonBlank
    options: Options
    explanation: NonBlank

    def columns(self) -> Dict[str, Any]:
        """Values by database column name."""
        options = {column: getattr(self.options, letter) for letter, column in OPTION_FIELDS.items()}
        return {"question": self.question, "explanation": self.explanation, **options}


class QuestionContent(TranslationContent):
    key: NonBlank
    correct: Literal["A", "B", "C", "D"]
    source: NonBlank
    active: bool = True

    def columns(self) -> Dict[str, Any]:
        return {
            **super().columns(),
            "correct_letter": self.correct,
            "source": self.source,
            "is_active": self.active,
        }


@dataclass
class Content:
    questions: List[QuestionContent]
    # language -> question key -> translation
    translations: Dict[str, Dict[str, TranslationContent]]
    warnings: List[str] = field(default_factory=list)


def _no_duplicate_names(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    """json keeps only the last of two equal names; reject them instead."""
    result: Dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"{name!r} appears twice in the same object")
        result[name] = value
    return result


def _parse(path: Path, adapter: TypeAdapter, problems: List[str]) -> Any:
    """The validated file, or None with the reasons added to `problems`."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_no_duplicate_names)
        return adapter.validate_python(data)
    except ValidationError as e:
        for error in e.errors():
            where = ".".join(str(part) for part in error["loc"])
            problems.append(f"{path.name}: {where}: {error['msg']}")
    except (OSError, ValueError) as e:
        problems.append(f"{path.name}: {e}")
    return None


def load_content(content_dir: Path = CONTENT_DIR) -> Content:
    """Read and validate every content file; raises ContentError listing all problems."""
    problems: List[str] = []
    warnings: List[str] = []

    questions = _parse(content_dir / "questions.json", TypeAdapter(List[QuestionContent]), problems)
    if questions is None:
        raise ContentError(problems)
    if not questions:
        problems.append("questions.json: no questions")
    keys = [question.key for question in questions]
    for key in sorted({key for key in keys if keys.count(key) > 1}):
        problems.append(f"questions.json: key {key!r} is used more than once")

    translations_dir = content_dir / "translations"
    files = {language: f"{language.replace(' ', '_')}.json" for language in TRANSLATION_LANGUAGES}
    for path in sorted(translations_dir.glob("*.json")):
        if path.name not in files.values():
            problems.append(f"{path.name}: not a supported language; expected one of {', '.join(files.values())}")

    translations: Dict[str, Dict[str, TranslationContent]] = {}
    for language, filename in files.items():
        path = translations_dir / filename
        if not path.exists():
            warnings.append(f"{language}: no {filename}; English is shown unless a translation is already stored")
            continue
        entries = _parse(path, TypeAdapter(Dict[str, TranslationContent]), problems)
        if entries is None:
            continue
        for key in entries.keys() - set(keys):
            problems.append(f"{filename}: {key!r} is not a key in questions.json")
        missing = [key for key in keys if key not in entries]
        if missing:
            warnings.append(
                f"{language}: not translated: {', '.join(missing)}; "
                "English is shown unless a translation is already stored"
            )
        translations[language] = entries

    if problems:
        raise ContentError(problems)
    return Content(questions=questions, translations=translations, warnings=warnings)


# --------------------------------------------------------------------------- #
# Plan (reads only)
# --------------------------------------------------------------------------- #

@dataclass
class SeedPlan:
    new_questions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    changed_questions: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # (question key, language) -> columns
    new_translations: Dict[Tuple[str, str], Dict[str, Any]] = field(default_factory=dict)
    changed_translations: Dict[Tuple[str, str], Dict[str, Any]] = field(default_factory=dict)
    # In the database but not in questions.json: reported, left alone.
    not_in_file: List[str] = field(default_factory=list)
    new_dates: Dict[date, str] = field(default_factory=dict)


def plan_dates(
    active_keys: Sequence[str], scheduled: Mapping[date, str], start: date, days: int
) -> Dict[date, str]:
    """Give each date without a question the least recently used active one.

    Never-used questions come first, in the order of `active_keys`. The questions
    of the day before and the day after are avoided when there is another choice.
    """
    schedule = dict(scheduled)
    last_used: Dict[str, date] = {}
    for day, key in schedule.items():
        last_used[key] = max(day, last_used.get(key, date.min))

    new_dates: Dict[date, str] = {}
    for offset in range(days if active_keys else 0):
        day = start + timedelta(days=offset)
        if day in schedule:
            continue
        neighbours = {schedule.get(day - ONE_DAY), schedule.get(day + ONE_DAY)}
        candidates = without_neighbours(active_keys, neighbours)
        key = min(candidates, key=lambda k: last_used.get(k, date.min))
        schedule[day] = new_dates[day] = key
        last_used[key] = max(day, last_used.get(key, date.min))
    return new_dates


def _differs(row: Any, columns: Mapping[str, Any]) -> bool:
    return any(getattr(row, name) != value for name, value in columns.items())


def build_plan(db: Session, content: Content, *, today: date, schedule_days: int) -> SeedPlan:
    """Compare the content with the database. Writes nothing."""
    plan = SeedPlan()
    stored = {row.key: row for row in db.scalars(select(DailyQuizQuestion).order_by(DailyQuizQuestion.id))}
    key_by_id = {row.id: key for key, row in stored.items()}
    stored_translations = {
        (key_by_id[row.question_id], row.language): row for row in db.scalars(select(DailyQuizTranslation))
    }

    for question in content.questions:
        columns = question.columns()
        if question.key not in stored:
            plan.new_questions[question.key] = columns
        elif _differs(stored[question.key], columns):
            plan.changed_questions[question.key] = columns

    for language, entries in content.translations.items():
        for key, translation in entries.items():
            columns = translation.columns()
            if (key, language) not in stored_translations:
                plan.new_translations[key, language] = columns
            elif _differs(stored_translations[key, language], columns):
                plan.changed_translations[key, language] = columns

    file_keys = {question.key for question in content.questions}
    plan.not_in_file = [key for key in stored if key not in file_keys]

    active_keys = [question.key for question in content.questions if question.active]
    active_keys += [key for key in plan.not_in_file if stored[key].is_active]
    scheduled = {
        day: key_by_id[question_id]
        for day, question_id in db.execute(select(DailyQuizSchedule.quiz_date, DailyQuizSchedule.question_id))
    }
    plan.new_dates = plan_dates(active_keys, scheduled, today, schedule_days)
    return plan


# --------------------------------------------------------------------------- #
# Apply
# --------------------------------------------------------------------------- #

def apply_plan(db: Session, plan: SeedPlan) -> int:
    """Write the plan without committing. Returns how many dates were added."""
    for key, columns in plan.new_questions.items():
        db.add(DailyQuizQuestion(key=key, **columns))
    db.flush()
    stored = {row.key: row for row in db.scalars(select(DailyQuizQuestion))}
    for key, columns in plan.changed_questions.items():
        for name, value in columns.items():
            setattr(stored[key], name, value)
    for (key, language), columns in {**plan.new_translations, **plan.changed_translations}.items():
        db.merge(DailyQuizTranslation(question_id=stored[key].id, language=language, **columns))
    db.flush()

    added = 0
    for day, key in plan.new_dates.items():
        # The API may have given the date a question since the plan was made; that one stays.
        result = db.execute(
            insert(DailyQuizSchedule)
            .values(quiz_date=day, question_id=stored[key].id)
            .on_conflict_do_nothing(index_elements=["quiz_date"])
        )
        added += result.rowcount
    return added


def print_plan(content: Content, plan: SeedPlan) -> None:
    total = len(content.questions)
    new, changed = len(plan.new_questions), len(plan.changed_questions)
    print(f"Questions:    {new} new, {changed} changed, {total - new - changed} unchanged")
    for key in plan.changed_questions:
        print(f"  changed: {key}")
    total = sum(len(entries) for entries in content.translations.values())
    new, changed = len(plan.new_translations), len(plan.changed_translations)
    print(f"Translations: {new} new, {changed} changed, {total - new - changed} unchanged")
    if plan.not_in_file:
        print(f"In the database but not in questions.json (left unchanged): {', '.join(plan.not_in_file)}")
    print(f"Dates:        {len(plan.new_dates)} to add")
    for day, key in plan.new_dates.items():
        print(f"  {day}  {key}")


def _non_negative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return number


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Seed the daily quiz questions, translations and schedule")
    parser.add_argument("--apply", action="store_true", help="write the changes (default: dry run)")
    parser.add_argument(
        "--schedule-days",
        type=_non_negative,
        default=DEFAULT_SCHEDULE_DAYS,
        metavar="N",
        help="give each of the N dates from today (UTC) a question if it has none (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    print(f"Target database: {settings.DB_HOST}:{settings.DB_PORT}/{settings.DB_NAME}", flush=True)

    try:
        content = load_content()
    except ContentError as e:
        print("The content files have errors; nothing was written:", file=sys.stderr)
        for problem in e.problems:
            print(f"  {problem}", file=sys.stderr)
        return 1
    for warning in content.warnings:
        print(f"WARNING: {warning}")

    # Leaving the block without a commit rolls back.
    with SessionLocal() as db:
        if not args.apply:
            db.execute(text("SET TRANSACTION READ ONLY"))
        try:
            plan = build_plan(db, content, today=utc_now().date(), schedule_days=args.schedule_days)
        except ProgrammingError as e:
            if isinstance(e.orig, UndefinedTable):
                print("The daily quiz tables do not exist; run `alembic upgrade head` first.", file=sys.stderr)
                return 1
            raise
        print_plan(content, plan)
        if not args.apply:
            print("Dry run: nothing was written. Re-run with --apply to write.")
            return 0
        added = apply_plan(db, plan)
        db.commit()
    print(f"Done. {added} date(s) added.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
