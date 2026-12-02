from typing import Annotated

from fastapi import Depends, HTTPException, Security
from fastapi.security import APIKeyHeader, OAuth2PasswordBearer

from .models import Role, User

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/users/login")
api_key_header = APIKeyHeader(name="X-API-Key")


async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)]) -> User:
    raise HTTPException(status_code=401)


async def get_current_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != Role.admin:
        raise HTTPException(status_code=403)
    return user


def verify_api_key(key: str = Security(api_key_header)) -> str:
    return key


def common_params(q: str | None = None, page: int = 1) -> dict:
    return {"q": q, "page": page}
