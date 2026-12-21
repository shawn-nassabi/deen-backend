from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from .base import CRUDBase
from ..models.personalized_primers import PersonalizedPrimer
from ..schemas.personalized_primers import PersonalizedPrimerCreate, PersonalizedPrimerUpdate


class CRUDPersonalizedPrimer(CRUDBase[PersonalizedPrimer, PersonalizedPrimerCreate, PersonalizedPrimerUpdate]):
    """CRUD operations for personalized primers"""

    def get_by_user_lesson_language(
        self,
        db: Session,
        user_id: str,
        lesson_id: int,
        language: str = "english",
    ) -> Optional[PersonalizedPrimer]:
        """The cached primer for (user, lesson, language) -- the full primary key (DEE-63)."""
        stmt = select(PersonalizedPrimer).where(
            PersonalizedPrimer.user_id == user_id,
            PersonalizedPrimer.lesson_id == lesson_id,
            PersonalizedPrimer.language == language,
        )
        return db.execute(stmt).scalars().first()

personalized_primer_crud = CRUDPersonalizedPrimer(PersonalizedPrimer)
