"""JWTBearer accepts a token only while it is valid and only from our issuer.

Tokens are signed for real with a throwaway ES256 key generated here. Every
rejection is a 403. No network: the JWKS fetch in `core.auth` is stubbed.
"""
from __future__ import annotations

import base64
import importlib
import json
import sys
import time
from typing import Any, Dict, Optional
from unittest.mock import patch

import pytest
from ecdsa import NIST256p, SigningKey
from fastapi import HTTPException
from jose.backends import ECKey
from jose.utils import base64url_encode
from starlette.requests import Request

from models.JWTBearer import JWKS, DevBypassBearer, JWTAuthorizationCredentials, JWTBearer

ISSUER = "https://project.supabase.test/auth/v1"
AUDIENCE = "authenticated"
KID = "test-kid"
SUB = "alice-sub-uuid"


def _keypair() -> tuple[str, str]:
    key = SigningKey.generate(curve=NIST256p)
    return key.to_pem().decode(), key.get_verifying_key().to_pem().decode()


PRIVATE_PEM, PUBLIC_PEM = _keypair()
JWK_DICT: Dict[str, Any] = {**ECKey(PUBLIC_PEM, "ES256").to_dict(), "kid": KID, "use": "sig"}
KEYS = JWKS(keys=[JWK_DICT])

_DROP = object()


def _claims(**overrides: Any) -> Dict[str, Any]:
    now = int(time.time())
    claims = {
        "sub": SUB,
        "iss": ISSUER,
        "aud": AUDIENCE,
        "iat": now,
        "exp": now + 3600,
        "email": "alice@example.com",
        **overrides,
    }
    return {k: v for k, v in claims.items() if v is not _DROP}


def _sign_raw(payload: bytes, kid: Any = KID, private_pem: str = PRIVATE_PEM) -> str:
    """ES256-sign arbitrary payload bytes (jose refuses to encode odd claims)."""
    header = json.dumps({"alg": "ES256", "typ": "JWT", "kid": kid}).encode()
    message = base64url_encode(header) + b"." + base64url_encode(payload)
    signature = ECKey(private_pem, "ES256").sign(message)
    return (message + b"." + base64url_encode(signature)).decode()


def _token(**overrides: Any) -> str:
    return _sign_raw(json.dumps(_claims(**overrides)).encode())


def _request(token: str) -> Request:
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    })


def _strict() -> JWTBearer:
    return JWTBearer(KEYS, issuer=ISSUER, audience=AUDIENCE)


async def _assert_403(bearer: Any, token: str) -> None:
    with pytest.raises(HTTPException) as exc:
        await bearer(_request(token))
    assert exc.value.status_code == 403


# --------------------------------------------------------------------------- #
# Accepted
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"aud": ["other", AUDIENCE]},
        {"nbf": int(time.time()) - 60},
        {"exp": int(time.time()) + 3600.5},
    ],
    ids=["plain", "aud-list", "past-nbf", "float-exp"],
)
async def test_valid_token_is_accepted(overrides: Dict[str, Any]) -> None:
    creds = await _strict()(_request(_token(**overrides)))
    assert isinstance(creds, JWTAuthorizationCredentials)
    assert creds.claims["sub"] == SUB
    assert creds.claims["email"] == "alice@example.com"
    assert creds.header["kid"] == KID


@pytest.mark.asyncio
async def test_clock_skew_within_leeway_is_accepted() -> None:
    now = int(time.time())
    assert await _strict()(_request(_token(exp=now - 10)))
    assert await _strict()(_request(_token(nbf=now + 10)))


# --------------------------------------------------------------------------- #
# Claims
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"exp": int(time.time()) - 3600},
        {"exp": int(time.time()) - 45},
        {"exp": _DROP},
        {"iss": "https://other-project.supabase.test/auth/v1"},
        {"iss": _DROP},
        {"aud": "anon"},
        {"aud": ["anon", "service"]},
        {"aud": _DROP},
        {"nbf": int(time.time()) + 3600},
    ],
    ids=[
        "expired", "expired-past-leeway", "no-exp", "foreign-iss", "no-iss",
        "wrong-aud", "wrong-aud-list", "no-aud", "future-nbf",
    ],
)
async def test_invalid_claims_are_403(overrides: Dict[str, Any]) -> None:
    await _assert_403(_strict(), _token(**overrides))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"exp": None},
        {"exp": "soon"},
        {"exp": "99999999999"},
        {"exp": [99999999999]},
        {"exp": {"at": 1}},
        {"exp": True},
        {"exp": float("inf")},
        {"exp": float("nan")},
        {"nbf": None},
        {"nbf": []},
        {"iat": {}},
        {"iss": [ISSUER]},
        {"iss": 7},
        {"aud": {"a": AUDIENCE}},
        {"aud": [1, AUDIENCE]},
        {"aud": None},
        {"sub": {"id": SUB}},
    ],
    ids=lambda o: repr(o),
)
async def test_odd_typed_claims_are_403_not_500(overrides: Dict[str, Any]) -> None:
    await _assert_403(_strict(), _token(**overrides))


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [b"[]", b'"text"', b"null", b"1", b"not json", b"\xff\xfe"])
async def test_non_dict_payload_is_403(payload: bytes) -> None:
    await _assert_403(_strict(), _sign_raw(payload))


# --------------------------------------------------------------------------- #
# Signature, key and algorithm
# --------------------------------------------------------------------------- #

def _b64_json(value: Dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


@pytest.mark.asyncio
async def test_tampered_payload_is_403() -> None:
    header, _, signature = _token().split(".")
    forged = _b64_json(_claims(sub="bob-sub-uuid"))
    await _assert_403(_strict(), f"{header}.{forged}.{signature}")


@pytest.mark.asyncio
async def test_token_signed_by_another_key_is_403() -> None:
    other_private, _ = _keypair()
    await _assert_403(
        _strict(), _sign_raw(json.dumps(_claims()).encode(), private_pem=other_private)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kid", ["unknown", None, ["x"], {"a": 1}], ids=repr)
async def test_unknown_or_odd_kid_is_403(kid: Any) -> None:
    await _assert_403(_strict(), _sign_raw(json.dumps(_claims()).encode(), kid=kid))


@pytest.mark.asyncio
@pytest.mark.parametrize("alg", ["none", "None", "NONE"])
async def test_alg_none_is_403(alg: str) -> None:
    unsigned = f"{_b64_json({'alg': alg, 'typ': 'JWT', 'kid': KID})}.{_b64_json(_claims())}."
    await _assert_403(_strict(), unsigned)


@pytest.mark.asyncio
async def test_hs256_signed_with_the_public_key_is_403() -> None:
    import hashlib
    import hmac

    message = f"{_b64_json({'alg': 'HS256', 'typ': 'JWT', 'kid': KID})}.{_b64_json(_claims())}"
    for secret in (PUBLIC_PEM.encode(), json.dumps(JWK_DICT).encode()):
        digest = hmac.new(secret, message.encode(), hashlib.sha256).digest()
        signature = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        await _assert_403(_strict(), f"{message}.{signature}")


@pytest.mark.asyncio
async def test_header_alg_must_match_the_jwk_even_with_a_good_signature() -> None:
    """The algorithm comes from the JWK, never from the token header."""
    message = f"{_b64_json({'alg': 'ES384', 'typ': 'JWT', 'kid': KID})}.{_b64_json(_claims())}"
    signature = ECKey(PRIVATE_PEM, "ES256").sign(message.encode())
    await _assert_403(_strict(), f"{message}.{base64url_encode(signature).decode()}")


@pytest.mark.asyncio
async def test_jwk_without_alg_is_403() -> None:
    keys = JWKS(keys=[{k: v for k, v in JWK_DICT.items() if k != "alg"}])
    bearer = JWTBearer(keys, issuer=ISSUER, audience=AUDIENCE)
    await _assert_403(bearer, _token())


# --------------------------------------------------------------------------- #
# Construction without issuer/audience, dev bypass, and the real wiring
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_without_issuer_and_audience_only_those_checks_are_skipped() -> None:
    bearer = JWTBearer(KEYS)
    assert await bearer(_request(_token(iss="https://elsewhere.test", aud="anything")))
    assert await bearer(_request(_token(iss=_DROP, aud=_DROP)))
    await _assert_403(bearer, _token(exp=int(time.time()) - 3600))
    await _assert_403(bearer, _token(exp=_DROP))


@pytest.mark.asyncio
async def test_dev_bypass_is_unchanged() -> None:
    creds = await DevBypassBearer(KEYS, env="development")(_request("anything"))
    assert creds.claims["sub"] == "dev-user-001"


@pytest.fixture(params=["https://project.supabase.test", "https://project.supabase.test/"])
def production_auth(request: pytest.FixtureRequest):
    """`core.auth.auth` as production builds it, from a private module copy."""
    original: Optional[Any] = sys.modules.pop("core.auth", None)
    try:
        with patch("core.config.SUPABASE_URL", request.param), \
             patch("core.config.ENV", "production"), \
             patch("requests.get") as get:
            get.return_value.json.return_value = {"keys": [JWK_DICT]}
            module = importlib.import_module("core.auth")
        yield module.auth
    finally:
        sys.modules.pop("core.auth", None)
        if original is not None:
            sys.modules["core.auth"] = original
            sys.modules["core"].auth = original


@pytest.mark.asyncio
async def test_production_auth_checks_issuer_and_audience(production_auth: Any) -> None:
    request = _request(_token())
    creds = await production_auth(request)
    assert creds.claims["sub"] == SUB
    assert request.state.user_id == SUB

    for bad in (
        {"iss": "https://other-project.supabase.test/auth/v1"},
        {"iss": _DROP},
        {"aud": "anon"},
        {"aud": _DROP},
        {"exp": int(time.time()) - 3600},
        {"exp": _DROP},
    ):
        await _assert_403(production_auth, _token(**bad))
