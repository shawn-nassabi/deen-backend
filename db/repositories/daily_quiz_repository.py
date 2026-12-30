from datetime import date
from typing import Dict, List, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.daily_quiz import (
    DailyQuizAnswer,
    DailyQuizQuestion,
    DailyQuizSchedule,
    DailyQuizTranslation,
)


class DailyQuizRepository:
    """Queries behind the question of the day.

    The two writes commit on their own and do nothing when the row already
    exists, so callers must read back to learn which concurrent write won.
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    async def scheduled_question(self, quiz_date: date) -> Optional[DailyQuizQuestion]:
        """The question for a date, active or not."""
        return await self.db.scalar(
            select(DailyQuizQuestion)
            .join(DailyQuizSchedule, DailyQuizSchedule.question_id == DailyQuizQuestion.id)
            .where(DailyQuizSchedule.quiz_date == quiz_date)
        )

    async def active_question_ids(self) -> List[int]:
        rows = await self.db.scalars(
            select(DailyQuizQuestion.id)
            .where(DailyQuizQuestion.is_active.is_(True))
            .order_by(DailyQuizQuestion.id)
        )
        return list(rows)

    async def question_ids_on(self, dates: Sequence[date]) -> List[int]:
        rows = await self.db.scalars(
            select(DailyQuizSchedule.question_id).where(DailyQuizSchedule.quiz_date.in_(dates))
        )
        return list(rows)

    async def schedule_if_missing(self, quiz_date: date, question_id: int) -> None:
        await self.db.execute(
            insert(DailyQuizSchedule)
            .values(quiz_date=quiz_date, question_id=question_id)
            .on_conflict_do_nothing(index_elements=["quiz_date"])
        )
        await self.db.commit()

    async def translation(self, question_id: int, language: str) -> Optional[DailyQuizTranslation]:
        return await self.db.get(DailyQuizTranslation, (question_id, language))

    async def selected_letters(self, user_id: str, up_to: date) -> Dict[date, str]:
        """The user's answers by date, ignoring dates after `up_to`."""
        rows = await self.db.execute(
            select(DailyQuizAnswer.quiz_date, DailyQuizAnswer.selected_letter).where(
                DailyQuizAnswer.user_id == user_id, DailyQuizAnswer.quiz_date <= up_to
            )
        )
        return {quiz_date: letter for quiz_date, letter in rows}

    async def add_answer_if_missing(
        self, *, user_id: str, quiz_date: date, question_id: int, selected_letter: str, is_correct: bool
    ) -> None:
        await self.db.execute(
            insert(DailyQuizAnswer)
            .values(
                user_id=user_id,
                quiz_date=quiz_date,
                question_id=question_id,
                selected_letter=selected_letter,
                is_correct=is_correct,
            )
            .on_conflict_do_nothing(index_elements=["user_id", "quiz_date"])
        )
        await self.db.commit()
