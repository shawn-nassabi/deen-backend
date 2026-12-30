"""Question of the day: questions, one question per date, translations, answers.

All four tables have row level security enabled and no policies (see the
migration), so only the backend, which owns them, can read them.
"""
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    ForeignKey,
    String,
    Text,
    TIMESTAMP,
    UniqueConstraint,
    true,
)
from sqlalchemy.sql import func

from ..session import Base


class DailyQuizQuestion(Base):
    __tablename__ = "daily_quiz_questions"
    __table_args__ = (
        UniqueConstraint("key", name="uq_daily_quiz_questions_key"),
        CheckConstraint(
            "correct_letter IN ('A', 'B', 'C', 'D')", name="ck_daily_quiz_questions_correct_letter"
        ),
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    # Stable name from scripts/daily_quiz/questions.json; the seed script upserts by it.
    key = Column(Text, nullable=False)
    question = Column(Text, nullable=False)
    option_a = Column(Text, nullable=False)
    option_b = Column(Text, nullable=False)
    option_c = Column(Text, nullable=False)
    option_d = Column(Text, nullable=False)
    correct_letter = Column(String(1), nullable=False)
    explanation = Column(Text, nullable=False)
    source = Column(Text, nullable=False)
    # Inactive questions get no new dates but keep the ones they already have.
    is_active = Column(Boolean, nullable=False, server_default=true())
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class DailyQuizSchedule(Base):
    """The question for a date. A row never changes once written."""

    __tablename__ = "daily_quiz_schedule"

    quiz_date = Column(Date, primary_key=True)
    question_id = Column(
        BigInteger, ForeignKey("daily_quiz_questions.id", ondelete="RESTRICT"), nullable=False
    )
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())


class DailyQuizTranslation(Base):
    """One question in one language. A NULL or blank field falls back to English."""

    __tablename__ = "daily_quiz_translations"

    question_id = Column(
        BigInteger, ForeignKey("daily_quiz_questions.id", ondelete="CASCADE"), primary_key=True
    )
    language = Column(Text, primary_key=True)
    question = Column(Text, nullable=True)
    option_a = Column(Text, nullable=True)
    option_b = Column(Text, nullable=True)
    option_c = Column(Text, nullable=True)
    option_d = Column(Text, nullable=True)
    explanation = Column(Text, nullable=True)


class DailyQuizAnswer(Base):
    """A user's first, final answer for a date."""

    __tablename__ = "daily_quiz_answers"
    __table_args__ = (
        UniqueConstraint("user_id", "quiz_date", name="uq_daily_quiz_answers_user_date"),
        CheckConstraint(
            "selected_letter IN ('A', 'B', 'C', 'D')", name="ck_daily_quiz_answers_selected_letter"
        ),
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    user_id = Column(String(128), nullable=False)
    quiz_date = Column(Date, nullable=False)
    question_id = Column(
        BigInteger, ForeignKey("daily_quiz_questions.id", ondelete="RESTRICT"), nullable=False
    )
    selected_letter = Column(String(1), nullable=False)
    # As judged when the user answered; responses use the question's current correct_letter.
    is_correct = Column(Boolean, nullable=False)
    answered_at = Column(TIMESTAMP(timezone=True), nullable=False, server_default=func.now())
