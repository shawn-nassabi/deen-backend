from datetime import date
from typing import List, Literal, Optional

from pydantic import BaseModel

from core.languages import DEFAULT_LANGUAGE, AppLanguage

Letter = Literal["A", "B", "C", "D"]


class DailyQuizAnswerRequest(BaseModel):
    local_date: date
    question_id: int
    selected: Letter
    language: AppLanguage = DEFAULT_LANGUAGE


class DailyQuizOption(BaseModel):
    letter: Letter
    text: str


class DailyQuizAnswerRead(BaseModel):
    selected: Letter
    correct: Letter
    is_correct: bool
    explanation: str


class DailyQuizStreak(BaseModel):
    count: int
    answered_today: bool


class DailyQuizRead(BaseModel):
    quiz_date: date
    question_id: int
    question: str
    options: List[DailyQuizOption]
    source: str
    # None until the user has answered; no other field may give the answer away.
    answer: Optional[DailyQuizAnswerRead] = None
    streak: DailyQuizStreak
