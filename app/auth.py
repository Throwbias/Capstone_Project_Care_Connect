from datetime import UTC, datetime, timedelta
from hashlib import scrypt
from hmac import compare_digest
from os import getenv
from secrets import token_bytes
from typing import Annotated, Literal
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestFormStrict
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .database import get_session
from .models import AppUser, PrototypeCredential

router = APIRouter(prefix='/api/v1/auth', tags=['Authentication'])
bearer = OAuth2PasswordBearer(tokenUrl='/api/v1/auth/token', auto_error=False)

_TOKEN_SECONDS = 900
_SALT_BYTES = 16
_DIGEST_BYTES = 32
_MAX_PASSWORD_BYTES = 1024
_TOKEN_HEADERS = {'Cache-Control': 'no-store', 'Pragma': 'no-cache'}


class AccessToken(BaseModel):
    access_token: str
    token_type: Literal['bearer'] = 'bearer'
    expires_in: int


def _jwt_settings() -> tuple[str, str, str]:
    secret = getenv('CARECONNECT_JWT_SECRET', '')
    issuer = getenv('CARECONNECT_JWT_ISSUER', '')
    audience = getenv('CARECONNECT_JWT_AUDIENCE', '')
    if len(secret.encode()) < 32 or not issuer or not audience:
        raise HTTPException(503, 'Authentication is unavailable')
    return secret, issuer, audience


def authenticated_actor_id(token: Annotated[str | None, Depends(bearer)]) -> UUID:
    unauthorized = HTTPException(
        401, 'Valid bearer authentication is required', headers={'WWW-Authenticate': 'Bearer'}
    )
    if not token:
        raise unauthorized

    secret, issuer, audience = _jwt_settings()
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=['HS256'],
            issuer=issuer,
            audience=audience,
            options={'require': ['sub', 'iss', 'aud', 'exp']},
        )
        return UUID(claims['sub'])
    except (jwt.InvalidTokenError, TypeError, ValueError):
        raise unauthorized from None


def _password_digest(password: bytes, salt: bytes) -> bytes:
    # OWASP's 32 MiB scrypt profile for password storage.
    return scrypt(password, salt=salt, n=2**15, r=8, p=3, dklen=_DIGEST_BYTES, maxmem=64 * 1024**2)


def hash_password(password: str) -> tuple[bytes, bytes]:
    encoded = password.encode()
    if not 1 <= len(encoded) <= _MAX_PASSWORD_BYTES:
        raise ValueError('Password must contain between 1 and 1024 bytes')
    salt = token_bytes(_SALT_BYTES)
    return salt, _password_digest(encoded, salt)


@router.post(
    '/token',
    response_model=AccessToken,
    responses={
        400: {'description': 'Credentials could not be verified'},
        503: {'description': 'Synthetic authentication unavailable'},
    },
)
def issue_prototype_token(
    form: Annotated[OAuth2PasswordRequestFormStrict, Depends()],
    session: Annotated[Session, Depends(get_session)],
    response: Response,
):
    if getenv('CARECONNECT_ENABLE_PROTOTYPE_PASSWORD_GRANT') != '1':
        raise HTTPException(503, 'Authentication is unavailable', headers=_TOKEN_HEADERS)

    secret, issuer, audience = _jwt_settings()
    invalid_grant = JSONResponse({'error': 'invalid_grant'}, status_code=400, headers=_TOKEN_HEADERS)
    password = form.password.encode()
    if not 1 <= len(password) <= _MAX_PASSWORD_BYTES:
        return invalid_grant

    credential = None
    if 1 <= len(form.username) <= 100:
        credential = session.scalar(
            select(PrototypeCredential)
            .join(AppUser, AppUser.id == PrototypeCredential.user_id)
            .where(PrototypeCredential.username == form.username, AppUser.is_active.is_(True))
        )
    salt = credential.password_salt if credential is not None else bytes(_SALT_BYTES)
    expected_digest = credential.password_digest if credential is not None else bytes(_DIGEST_BYTES)
    if not compare_digest(_password_digest(password, salt), expected_digest) or credential is None:
        return invalid_grant

    issued_at = datetime.now(UTC)
    token = jwt.encode(
        {
            'sub': str(credential.user_id),
            'iss': issuer,
            'aud': audience,
            'iat': issued_at,
            'exp': issued_at + timedelta(seconds=_TOKEN_SECONDS),
        },
        secret,
        algorithm='HS256',
    )
    response.headers.update(_TOKEN_HEADERS)
    return AccessToken(access_token=token, expires_in=_TOKEN_SECONDS)
