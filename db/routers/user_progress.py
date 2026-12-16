from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from starlette.status import HTTP_403_FORBIDDEN
from ..session import get_db
from ..crud.user_progress import user_progress_crud
from ..models.user_progress import UserProgress
from ..schemas.user_progress import UserProgressCreate, UserProgressRead, UserProgressUpdate
from core.auth import auth
from core.authz import current_user_id

# Per-user data: every route needs a valid token and only ever touches the
# caller's own rows (`user_id` == token `sub`). A client-supplied user_id that
# names someone else is a 403; a row owned by someone else is a 403.
router = APIRouter(prefix="/user-progress", tags=["user_progress"], dependencies=[Depends(auth)])


def _forbid_other_user(requested_user_id: Optional[str], caller_id: str) -> None:
    if requested_user_id is not None and requested_user_id != caller_id:
        raise HTTPException(HTTP_403_FORBIDDEN, "Cannot access another user's progress")


def _get_owned_or_error(db: Session, progress_id: int, caller_id: str) -> UserProgress:
    obj = user_progress_crud.get(db, progress_id)
    if not obj:
        raise HTTPException(404, "User progress not found")
    if obj.user_id != caller_id:
        raise HTTPException(HTTP_403_FORBIDDEN, "Cannot access another user's progress")
    return obj


@router.post("", response_model=UserProgressRead)
def create_user_progress(
    payload: UserProgressCreate,
    db: Session = Depends(get_db),
    caller_id: str = Depends(current_user_id),
):
    _forbid_other_user(payload.user_id, caller_id)
    return user_progress_crud.create(db, payload)

@router.get("", response_model=List[UserProgressRead])
def list_user_progress(
    db: Session = Depends(get_db),
    caller_id: str = Depends(current_user_id),
    user_id: Optional[str] = None,
    lesson_id: Optional[int] = None,
    content_id: Optional[int] = None,
    skip: int = 0,
    limit: int = Query(200, le=1000),
):
    # `user_id` stays accepted for client compatibility but must be the caller;
    # the filter below is always the caller, never the client value.
    _forbid_other_user(user_id, caller_id)
    q = db.query(UserProgress).filter(UserProgress.user_id == caller_id)
    if lesson_id is not None:
        q = q.filter(UserProgress.lesson_id == lesson_id)
    if content_id is not None:
        q = q.filter(UserProgress.content_id == content_id)
    q = q.order_by(UserProgress.updated_at.desc())
    return q.offset(skip).limit(limit).all()

@router.get("/{progress_id}", response_model=UserProgressRead)
def get_user_progress(
    progress_id: int,
    db: Session = Depends(get_db),
    caller_id: str = Depends(current_user_id),
):
    return _get_owned_or_error(db, progress_id, caller_id)

@router.patch("/{progress_id}", response_model=UserProgressRead)
def update_user_progress(
    progress_id: int,
    payload: UserProgressUpdate,
    db: Session = Depends(get_db),
    caller_id: str = Depends(current_user_id),
):
    obj = _get_owned_or_error(db, progress_id, caller_id)
    _forbid_other_user(payload.user_id, caller_id)  # no reassigning rows to another user
    return user_progress_crud.update(db, obj, payload)

@router.delete("/{progress_id}", status_code=204)
def delete_user_progress(
    progress_id: int,
    db: Session = Depends(get_db),
    caller_id: str = Depends(current_user_id),
):
    obj = _get_owned_or_error(db, progress_id, caller_id)
    user_progress_crud.delete(db, obj)
    return
