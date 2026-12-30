"""
Daily quiz API endpoints.

The question of the day, the caller's answer to it and their streak. The user
always comes from the token.
"""

from contextlib import contextmanager
from datetime import date, datetime
from typing import Annotated, Iterator

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from core.authz import current_user_id
from core.languages import DEFAULT_LANGUAGE, AppLanguage
from db.async_session import get_db_async
from db.repositories.daily_quiz_repository import DailyQuizRepository
from db.schemas.daily_quiz import DailyQuizAnswerRequest, DailyQuizRead
from services.daily_quiz_service import (
    DailyQuizService,
    InvalidLocalDateError,
    NoActiveQuestionsError,
    QuestionMismatchError,
    utc_now,
)

router = APIRouter(prefix="/daily-quiz", tags=["daily-quiz"])


def get_repository(db: AsyncSession = Depends(get_db_async)) -> DailyQuizRepository:
    return DailyQuizRepository(db)


def get_service(
    repository: DailyQuizRepository = Depends(get_repository),
    now: datetime = Depends(utc_now),
) -> DailyQuizService:
    return DailyQuizService(repository, now)


@contextmanager
def _service_errors_as_http() -> Iterator[None]:
    try:
        yield
    except InvalidLocalDateError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except QuestionMismatchError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except NoActiveQuestionsError:
        raise HTTPException(status_code=503, detail="Daily quiz is not available")


@router.get("/today", response_model=DailyQuizRead)
async def get_daily_quiz(
    local_date: Annotated[date, Query(description="The user's device-local date (YYYY-MM-DD)")],
    user_id: str = Depends(current_user_id),
    service: DailyQuizService = Depends(get_service),
    # Annotated form so AppLanguage's validator runs (a `= Query(...)` default skips it).
    language: Annotated[
        AppLanguage, Query(description="App display language; untranslated text falls back to English")
    ] = DEFAULT_LANGUAGE,
) -> DailyQuizRead:
    """
    The question for `local_date`, with the caller's answer (if any) and streak.

    `answer` is null until the caller has answered that date's question.
    """
    with _service_errors_as_http():
        return await service.get_quiz(user_id=user_id, local_date=local_date, language=language)


@router.post("/answer", response_model=DailyQuizRead)
async def answer_daily_quiz(
    payload: DailyQuizAnswerRequest,
    user_id: str = Depends(current_user_id),
    service: DailyQuizService = Depends(get_service),
) -> DailyQuizRead:
    """
    Answer the question for `local_date`.

    The first answer for a date is final: repeating the call returns the stored result.
    409 if `question_id` is not the question scheduled for that date.
    """
    with _service_errors_as_http():
        return await service.submit_answer(
            user_id=user_id,
            local_date=payload.local_date,
            question_id=payload.question_id,
            selected=payload.selected,
            language=payload.language,
        )
