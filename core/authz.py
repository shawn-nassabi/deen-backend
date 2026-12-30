"""Authorization helpers shared by the routers in `api/` and `db/routers/`.

Authentication is `core.auth.auth` (Supabase JWT; dev bypass when
ENV=development). This module adds the checks the routers need on top:

- **Caller identity**: `current_user_id` returns the token's `sub` claim (the
  Supabase user id, the same value clients store in `user_progress.user_id`).
  `forbid_other_user` rejects a client-supplied user id that is not the caller.
- **Admins**: there is no admin role or claim anywhere else in the
  codebase, so writes to shared course content (lessons, lesson content,
  hikmah trees), quiz authoring and `/admin/memory` are limited to an allowlist
  of Supabase user ids read from the `ADMIN_USER_IDS` env var (comma-separated).
  Unset or empty means nobody is an admin; content is then managed directly in
  the database.

Every failure is a 403, matching what `JWTBearer` returns for a missing or
invalid token.
"""
from __future__ import annotations

import os
from typing import FrozenSet, Optional

from fastapi import Depends, HTTPException
from starlette.status import HTTP_403_FORBIDDEN

from core.auth import auth
from models.JWTBearer import JWTAuthorizationCredentials

ADMIN_USER_IDS_ENV = "ADMIN_USER_IDS"


def admin_user_ids() -> FrozenSet[str]:
    """Parse `ADMIN_USER_IDS` on every call so a config change needs no code path reload."""
    raw = os.getenv(ADMIN_USER_IDS_ENV, "")
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def is_admin(user_id: Optional[str]) -> bool:
    return bool(user_id) and user_id in admin_user_ids()


def require_user_id(credentials: Optional[JWTAuthorizationCredentials]) -> str:
    """Return the token's `sub`, or 403 when there is no usable identity."""
    user_id = credentials.claims.get("sub") if credentials else None
    if not user_id:
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail="Invalid token: missing user identifier")
    return str(user_id)


def caller_email(credentials: Optional[JWTAuthorizationCredentials]) -> Optional[str]:
    """The token's `email` claim, lower-cased, or None."""
    email = credentials.claims.get("email") if credentials else None
    return email.strip().lower() if isinstance(email, str) and email.strip() else None


def forbid_other_user(
    requested_user_id: Optional[str],
    caller_id: str,
    detail: str = "Cannot act as another user",
) -> None:
    """403 when a client-supplied user id is present and is not the caller's."""
    if requested_user_id is not None and requested_user_id != caller_id:
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail=detail)


async def current_user_id(
    credentials: JWTAuthorizationCredentials = Depends(auth),
) -> str:
    """Dependency: the authenticated caller's user id."""
    return require_user_id(credentials)


async def require_admin(
    credentials: JWTAuthorizationCredentials = Depends(auth),
) -> str:
    """Dependency: 403 unless the caller is in `ADMIN_USER_IDS`."""
    user_id = require_user_id(credentials)
    if not is_admin(user_id):
        raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail="Admin access required")
    return user_id
