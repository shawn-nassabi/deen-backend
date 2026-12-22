"""A malformed bearer token must be rejected with 403, never crash with 500."""
from __future__ import annotations

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from models.JWTBearer import JWKS, JWTBearer


def _request(token: str) -> Request:
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["x", "abc.def", "a.b.c.d", "not-a-jwt.still.bad"])
async def test_malformed_token_is_403(token: str) -> None:
    bearer = JWTBearer(JWKS(keys=[]))
    with pytest.raises(HTTPException) as exc:
        await bearer(_request(token))
    assert exc.value.status_code == 403
