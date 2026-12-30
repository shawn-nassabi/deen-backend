from typing import Dict, Optional, List
from typing import Any

from fastapi import HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import JWTError, jwt
from pydantic import BaseModel
from starlette.requests import Request
from starlette.status import HTTP_403_FORBIDDEN

JWK = Dict[str, Any]

# Clock skew allowed on `exp` and `nbf`.
CLAIM_LEEWAY_SECONDS = 30


class JWKS(BaseModel):
    keys: List[JWK]


class JWTAuthorizationCredentials(BaseModel):
    jwt_token: str
    header: Dict[str, Any]
    claims: Dict[str, Any]
    signature: str
    message: str


class JWTBearer(HTTPBearer):
    """Verify a bearer JWT against a JWKS; every rejection is a 403.

    `exp` is always required and enforced (`nbf` when present). `issuer` and
    `audience` are required and enforced when given; omitting one skips only
    that check. Production (`core/auth.py`) always passes both.
    """

    def __init__(
        self,
        jwks: JWKS,
        auto_error: bool = True,
        issuer: Optional[str] = None,
        audience: Optional[str] = None,
    ):
        super().__init__(auto_error=auto_error)

        self.kid_to_jwk = {jwk["kid"]: jwk for jwk in jwks.keys}
        self._issuer = issuer
        self._audience = audience

    def _verified_claims(self, jwt_token: str, header: Dict[str, Any]) -> Dict[str, Any]:
        """Return the claims once signature and claims check out; raises otherwise."""
        try:
            public_key = self.kid_to_jwk[header["kid"]]
        except KeyError:
            raise HTTPException(
                status_code=HTTP_403_FORBIDDEN, detail="JWK public key not found"
            )

        claims = jwt.decode(
            jwt_token,
            public_key,
            # The key decides the algorithm, never the token header.
            algorithms=[public_key["alg"]],
            issuer=self._issuer,
            audience=self._audience,
            options={
                "leeway": CLAIM_LEEWAY_SECONDS,
                # jose ignores a missing claim unless it is required...
                "require_exp": True,
                "require_iss": self._issuer is not None,
                "require_aud": self._audience is not None,
                # ...and rejects any `aud` when no audience is given.
                "verify_aud": self._audience is not None,
            },
        )

        # jose coerces these with int(), which also accepts "123" and True.
        for name in ("exp", "nbf"):
            if name in claims and type(claims[name]) not in (int, float):
                raise JWTError(f"{name} must be a number")

        return claims

    async def __call__(self, request: Request) -> Optional[JWTAuthorizationCredentials]:
        credentials: HTTPAuthorizationCredentials = await super().__call__(request)

        if credentials:
            if not credentials.scheme == "Bearer":
                raise HTTPException(
                    status_code=HTTP_403_FORBIDDEN, detail="Wrong authentication method"
                )

            jwt_token = credentials.credentials

            if jwt_token.count(".") != 2:
                # Not a JWS compact token (header.payload.signature): reject
                # instead of crashing the unpack below with a 500.
                raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail="JWK invalid")

            message, signature = jwt_token.rsplit(".", 1)

            try:
                header = jwt.get_unverified_header(jwt_token)
                return JWTAuthorizationCredentials(
                    jwt_token=jwt_token,
                    header=header,
                    claims=self._verified_claims(jwt_token, header),
                    signature=signature,
                    message=message,
                )
            except HTTPException:
                raise
            except Exception:
                # Bad signature or claims, or malformed input that jose lets
                # escape as another exception type (e.g. TypeError on a null
                # `nbf`, an unhashable `kid`).
                raise HTTPException(status_code=HTTP_403_FORBIDDEN, detail="JWK invalid")


class DevBypassBearer(HTTPBearer):
    """
    In ENV=development: skips JWKS verification and returns mock credentials.
    In ENV=production: delegates entirely to JWTBearer (strict verification).
    """

    def __init__(
        self,
        jwks: JWKS,
        env: str = "development",
        issuer: Optional[str] = None,
        audience: Optional[str] = None,
    ):
        super().__init__(auto_error=True)
        self._env = env
        self._strict = JWTBearer(jwks, auto_error=True, issuer=issuer, audience=audience)

    async def __call__(self, request: Request) -> Optional[JWTAuthorizationCredentials]:
        if self._env != "development":
            return await self._strict(request)

        # Development bypass: always return mock credentials, regardless of token
        return JWTAuthorizationCredentials(
            jwt_token="dev-bypass",
            header={"alg": "HS256", "typ": "JWT"},
            claims={"sub": "dev-user-001", "email": "dev@local.test"},
            signature="dev",
            message="dev",
        )
