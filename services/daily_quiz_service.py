"""Question of the day: which question a date gets, answering it, and streaks.

"Today" is the user's device-local date, sent by the app. The rules at the top
of this module are pure functions; `DailyQuizService` applies them to the data
in `DailyQuizRepository`.
"""
from __future__ import annotations

import logging
import random
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Collection, List, Optional, Sequence, TypeVar

from core.languages import is_default_language
from db.models.daily_quiz import DailyQuizQuestion, DailyQuizTranslation
from db.repositories.daily_quiz_repository import DailyQuizRepository
from db.schemas.daily_quiz import (
    DailyQuizAnswerRead,
    DailyQuizOption,
    DailyQuizRead,
    DailyQuizStreak,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

ONE_DAY = timedelta(days=1)
# The time zones furthest behind and ahead of UTC.
EARLIEST_UTC_OFFSET = timedelta(hours=-12)
LATEST_UTC_OFFSET = timedelta(hours=14)

# Option letter -> column name on both the question and the translation tables.
OPTION_FIELDS = {"A": "option_a", "B": "option_b", "C": "option_c", "D": "option_d"}


class InvalidLocalDateError(ValueError):
    """`local_date` is not the current date in any time zone."""


class QuestionMismatchError(ValueError):
    """The answered question is not the one scheduled for that date."""


class NoActiveQuestionsError(LookupError):
    """The date has no question and there is none to allocate (not seeded)."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def is_current_local_date(local_date: date, now: datetime) -> bool:
    """True when it is `local_date` somewhere at `now` (UTC-12 to UTC+14)."""
    now_utc = now.astimezone(timezone.utc)
    return (now_utc + EARLIEST_UTC_OFFSET).date() <= local_date <= (now_utc + LATEST_UTC_OFFSET).date()


def compute_streak(answered_dates: Collection[date], local_date: date) -> DailyQuizStreak:
    """Consecutive answered dates ending at `local_date`, or the day before if it is unanswered."""
    answered_today = local_date in answered_dates
    day = local_date if answered_today else local_date - ONE_DAY
    count = 0
    while day in answered_dates:
        count += 1
        day -= ONE_DAY
    return DailyQuizStreak(count=count, answered_today=answered_today)


def without_neighbours(questions: Sequence[T], neighbours: Collection[T]) -> List[T]:
    """Drop the questions of the day before and the day after, unless that leaves none."""
    return [q for q in questions if q not in neighbours] or list(questions)


def localized(english: str, translated: Optional[str]) -> str:
    return translated if translated and translated.strip() else english


class DailyQuizService:
    """Serves one request: `now` is fixed when the request starts."""

    def __init__(
        self,
        repository: DailyQuizRepository,
        now: datetime,
        choose: Callable[[Sequence[int]], int] = random.choice,
    ):
        self.repository = repository
        self.now = now
        self.choose = choose

    async def get_quiz(self, *, user_id: str, local_date: date, language: str) -> DailyQuizRead:
        question = await self._question_for(local_date)
        return await self._read(question, user_id, local_date, language)

    async def submit_answer(
        self, *, user_id: str, local_date: date, question_id: int, selected: str, language: str
    ) -> DailyQuizRead:
        """Store the first answer for the date; later ones return the stored result."""
        question = await self._question_for(local_date)
        if question_id != question.id:
            raise QuestionMismatchError(f"Question {question_id} is not the question for {local_date}")
        await self.repository.add_answer_if_missing(
            user_id=user_id,
            quiz_date=local_date,
            question_id=question.id,
            selected_letter=selected,
            is_correct=selected == question.correct_letter,
        )
        return await self._read(question, user_id, local_date, language)

    async def _question_for(self, local_date: date) -> DailyQuizQuestion:
        """The date's question; a date the seed script did not reach gets a random one."""
        if not is_current_local_date(local_date, self.now):
            raise InvalidLocalDateError(f"local_date {local_date} is not the current date in any time zone")

        question = await self.repository.scheduled_question(local_date)
        if question is not None:
            return question

        active = await self.repository.active_question_ids()
        if not active:
            raise NoActiveQuestionsError("No active daily quiz questions")
        neighbours = await self.repository.question_ids_on([local_date - ONE_DAY, local_date + ONE_DAY])
        picked = self.choose(without_neighbours(active, neighbours))
        logger.warning("No daily quiz question was scheduled for %s; picking one at random", local_date)
        await self.repository.schedule_if_missing(local_date, picked)
        # A simultaneous request may have saved another pick first: use what is stored.
        question = await self.repository.scheduled_question(local_date)
        if question is None:
            raise RuntimeError(f"Daily quiz question for {local_date} was not saved")
        return question

    async def _read(
        self, question: DailyQuizQuestion, user_id: str, local_date: date, language: str
    ) -> DailyQuizRead:
        translation: Optional[DailyQuizTranslation] = None
        if not is_default_language(language):
            translation = await self.repository.translation(question.id, language)

        def text(field: str) -> str:
            return localized(getattr(question, field), getattr(translation, field, None))

        # One query for both, so `answer` and `streak` cannot disagree.
        letters = await self.repository.selected_letters(user_id, up_to=local_date)
        selected = letters.get(local_date)
        answer = None
        if selected is not None:
            answer = DailyQuizAnswerRead(
                selected=selected,
                correct=question.correct_letter,
                is_correct=selected == question.correct_letter,
                explanation=text("explanation"),
            )
        return DailyQuizRead(
            quiz_date=local_date,
            question_id=question.id,
            question=text("question"),
            options=[
                DailyQuizOption(letter=letter, text=text(field)) for letter, field in OPTION_FIELDS.items()
            ],
            source=question.source,
            answer=answer,
            streak=compute_streak(letters.keys(), local_date),
        )
