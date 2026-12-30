"""scripts/seed_daily_quiz.py without a database: content validation and date planning."""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Dict

import pytest

from core.languages import TRANSLATION_LANGUAGES
from scripts import seed_daily_quiz as seed

START = date(2026, 12, 31)


def _day(offset: int) -> date:
    return START + timedelta(days=offset)


def _translation(**overrides: Any) -> Dict[str, Any]:
    entry = {"question": "Q?", "options": {"A": "a", "B": "b", "C": "c", "D": "d"}, "explanation": "E."}
    return {**entry, **overrides}


def _question(key: str, **overrides: Any) -> Dict[str, Any]:
    return {"key": key, **_translation(), "correct": "A", "source": "Quran 1:1", **overrides}


@pytest.fixture
def content_dir(tmp_path: Path) -> Path:
    """Two valid questions, translated into every language."""
    (tmp_path / "translations").mkdir()
    _write(tmp_path, "questions", [_question("one"), _question("two", active=False)])
    for language in TRANSLATION_LANGUAGES:
        _write(tmp_path, f"translations/{language.replace(' ', '_')}", {"one": _translation(), "two": _translation()})
    return tmp_path


def _write(content_dir: Path, name: str, data: Any) -> None:
    (content_dir / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")


def _problems(content_dir: Path) -> str:
    with pytest.raises(seed.ContentError) as error:
        seed.load_content(content_dir)
    return "\n".join(error.value.problems)


# --------------------------------------------------------------------------- #
# Content files
# --------------------------------------------------------------------------- #

def test_the_real_content_is_valid() -> None:
    """Raises ContentError, listing the problems, when an edit to scripts/daily_quiz/ breaks a file."""
    assert seed.load_content().questions


def test_valid_content_has_no_warnings(content_dir: Path) -> None:
    content = seed.load_content(content_dir)
    assert content.warnings == []
    assert set(content.translations) == set(TRANSLATION_LANGUAGES)
    assert [q.active for q in content.questions] == [True, False]
    assert content.questions[0].columns() == {
        "question": "Q?", "option_a": "a", "option_b": "b", "option_c": "c", "option_d": "d",
        "correct_letter": "A", "explanation": "E.", "source": "Quran 1:1", "is_active": True,
    }


def test_missing_language_file_and_missing_key_are_warnings(content_dir: Path) -> None:
    (content_dir / "translations" / "bahasa_melayu.json").unlink()
    _write(content_dir, "translations/urdu", {"one": _translation()})
    content = seed.load_content(content_dir)
    assert "bahasa melayu" not in content.translations
    assert len(content.warnings) == 2
    assert any("bahasa_melayu.json" in w for w in content.warnings)
    assert any("urdu" in w and "two" in w for w in content.warnings)


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"correct": "E"}, "correct"),
        ({"question": "  "}, "question"),
        ({"source": None}, "source"),
        ({"options": {"A": "a", "B": "b", "C": "c"}}, "options.D"),
        ({"options": {"A": "a", "B": "a", "C": "c", "D": "d"}}, "same text"),
        ({"explantion": "typo"}, "explantion"),
        ({"active": "no"}, "active"),
        ({"key": "one"}, "more than once"),
    ],
)
def test_malformed_question_is_an_error(content_dir: Path, overrides: Dict[str, Any], expected: str) -> None:
    _write(content_dir, "questions", [_question("one"), {**_question("two"), **overrides}])
    problems = _problems(content_dir)
    assert "questions.json" in problems and expected in problems


@pytest.mark.parametrize(
    "write,expected",
    [
        (lambda d: _write(d, "translations/urdu", {"one": _translation(question="")}), "one.question"),
        (lambda d: _write(d, "translations/urdu", {"three": _translation()}), "'three' is not a key"),
        (lambda d: _write(d, "translations/urdu", [_translation()]), "urdu.json"),
        (lambda d: _write(d, "translations/malay", {}), "malay.json: not a supported language"),
        (lambda d: (d / "translations" / "urdu.json").write_text('{"one": '), "urdu.json"),
        (lambda d: (d / "translations" / "urdu.json").write_text('{"one": 1, "one": 2}'), "appears twice"),
    ],
    ids=["blank-field", "unknown-key", "wrong-shape", "unknown-language", "invalid-json", "duplicate-key"],
)
def test_malformed_translation_is_an_error(
    content_dir: Path, write: Callable[[Path], Any], expected: str
) -> None:
    write(content_dir)
    assert expected in _problems(content_dir)


def test_all_problems_are_reported_together(content_dir: Path) -> None:
    _write(content_dir, "translations/urdu", {"one": _translation(question="")})
    _write(content_dir, "translations/farsi", {"one": _translation(explanation="")})
    problems = _problems(content_dir)
    assert "urdu.json" in problems and "farsi.json" in problems


def test_malformed_content_stops_before_the_database(
    content_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(content_dir, "questions", [])
    load = seed.load_content
    monkeypatch.setattr(seed, "load_content", lambda: load(content_dir))
    monkeypatch.setattr(seed, "SessionLocal", lambda: pytest.fail("connected to the database"))
    assert seed.main(["--apply"]) == 1
    out, err = capsys.readouterr()
    assert out.startswith("Target database: ")
    assert "no questions" in err


# --------------------------------------------------------------------------- #
# Dates
# --------------------------------------------------------------------------- #

def test_dates_rotate_through_every_question_before_repeating() -> None:
    planned = seed.plan_dates(["a", "b", "c"], {}, START, 7)
    assert planned == dict(zip((_day(n) for n in range(7)), "abcabca"))


def test_dates_use_the_least_recently_used_question_and_keep_existing_ones() -> None:
    scheduled = {_day(-3): "b", _day(-2): "a", _day(-1): "c", _day(1): "b"}
    planned = seed.plan_dates(["a", "b", "c", "new"], scheduled, START, 4)
    assert planned == {_day(0): "new", _day(2): "a", _day(3): "c"}


def test_dates_avoid_the_questions_next_to_them() -> None:
    # "a" is used least recently, but it is also tomorrow's question.
    scheduled = {_day(-1): "a", _day(1): "a", _day(2): "b"}
    assert seed.plan_dates(["a", "b"], scheduled, START, 1) == {START: "b"}


def test_one_question_repeats_and_none_plans_nothing() -> None:
    assert seed.plan_dates(["a"], {}, START, 2) == {_day(0): "a", _day(1): "a"}
    assert seed.plan_dates([], {}, START, 2) == {}
