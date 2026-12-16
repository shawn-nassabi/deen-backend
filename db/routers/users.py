from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session
from starlette.status import HTTP_403_FORBIDDEN
from ..session import get_db
from ..crud.users import user_crud
from ..models.users import User
from ..schemas.users import UserCreate, UserRead, UserUpdate
from core.auth import auth
from core.authz import caller_email, is_admin, require_admin, require_user_id
from models.JWTBearer import JWTAuthorizationCredentials

# The legacy `users` table is keyed by an integer id and is not linked to the
# Supabase user id, so "own record" means the row whose email equals the token's
# `email` claim (case-insensitive). Admins (ADMIN_USER_IDS) can see and edit
# every row; creating and deleting rows is admin-only (account deletion goes
# through DELETE /account/me).
router = APIRouter(prefix="/users", tags=["users"], dependencies=[Depends(auth)])


def _is_own_record(obj: User, credentials: JWTAuthorizationCredentials) -> bool:
    email = caller_email(credentials)
    return bool(email) and (obj.email or "").strip().lower() == email


def _get_accessible_or_error(
    db: Session, user_id: int, credentials: JWTAuthorizationCredentials
) -> User:
    caller_id = require_user_id(credentials)
    obj = user_crud.get(db, user_id)
    if not obj:
        raise HTTPException(404, "User not found")
    if not is_admin(caller_id) and not _is_own_record(obj, credentials):
        raise HTTPException(HTTP_403_FORBIDDEN, "Cannot access another user's record")
    return obj


@router.post("", response_model=UserRead)
def create_user(payload: UserCreate, db: Session = Depends(get_db), _admin: str = Depends(require_admin)):
    return user_crud.create(db, payload)

@router.get("", response_model=List[UserRead])
def list_users(
    db: Session = Depends(get_db),
    credentials: JWTAuthorizationCredentials = Depends(auth),
    q: Optional[str] = Query(None, description="Search by display_name or email"),
    is_active: Optional[bool] = None,
    skip: int = 0,
    limit: int = Query(100, le=500),
):
    caller_id = require_user_id(credentials)
    query = db.query(User)
    if not is_admin(caller_id):
        # Non-admins only ever see their own record.
        email = caller_email(credentials)
        if not email:
            return []
        query = query.filter(func.lower(User.email) == email)
    if q:
        like = f"%{q}%"
        query = query.filter((User.display_name.ilike(like)) | (User.email.ilike(like)))
    if is_active is not None:
        query = query.filter(User.is_active == is_active)
    query = query.order_by(User.id.asc())
    return query.offset(skip).limit(limit).all()

@router.get("/{user_id}", response_model=UserRead)
def get_user(
    user_id: int,
    db: Session = Depends(get_db),
    credentials: JWTAuthorizationCredentials = Depends(auth),
):
    return _get_accessible_or_error(db, user_id, credentials)

@router.patch("/{user_id}", response_model=UserRead)
def update_user(
    user_id: int,
    payload: UserUpdate,
    db: Session = Depends(get_db),
    credentials: JWTAuthorizationCredentials = Depends(auth),
):
    obj = _get_accessible_or_error(db, user_id, credentials)
    if not is_admin(require_user_id(credentials)):
        # A user may edit their profile but not their role, nor move the record
        # to an email that is not theirs (which would detach it from them).
        if payload.role is not None:
            raise HTTPException(HTTP_403_FORBIDDEN, "Only admins can change a user's role")
        if payload.email is not None and payload.email.strip().lower() != caller_email(credentials):
            raise HTTPException(HTTP_403_FORBIDDEN, "Cannot change email to another address")
    return user_crud.update(db, obj, payload)

@router.delete("/{user_id}", status_code=204)
def delete_user(user_id: int, db: Session = Depends(get_db), _admin: str = Depends(require_admin)):
    obj = user_crud.get(db, user_id)
    if not obj:
        raise HTTPException(404, "User not found")
    user_crud.delete(db, obj)
    return
