from typing import Annotated

from fastapi import APIRouter, Body, Cookie, Depends, Form, Header, Path, Query, status

from ..deps import common_params, get_current_user, oauth2_scheme
from ..models import Message, Page, Role, User, UserCreate, UserUpdate

router = APIRouter(prefix="/users", tags=["users"], responses={404: {"description": "Not found"}})


@router.get("/", response_model=list[User])
async def list_users(
    skip: int = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
    role: Role | None = None,
    commons: dict = Depends(common_params),
):
    """List users.

    Returns users ordered by id.
    """
    return []


@router.post("/", response_model=User, status_code=status.HTTP_201_CREATED)
async def create_user(user: UserCreate, x_request_id: Annotated[str | None, Header()] = None):
    return user


@router.post("/login")
async def login(username: str = Form(...), password: str = Form(..., min_length=8)) -> dict[str, str]:
    return {"access_token": username, "token_type": "bearer"}


@router.get("/me")
async def read_me(current: Annotated[User, Depends(get_current_user)]) -> User:
    return current


@router.get("/search/", deprecated=True, summary="Search users")
def search_users(
    q: Annotated[list[str] | None, Query(alias="term")] = None,
    session: Annotated[str | None, Cookie()] = None,
    x_tenant: Annotated[str, Header(convert_underscores=False)] = "default",
) -> Page[User]:
    return Page[User](items=[], total=0)


@router.get("/{user_id}", responses={404: {"model": Message}})
async def get_user(user_id: Annotated[int, Path(gt=0, description="The user id")], include_items: bool = False) -> User:
    raise NotImplementedError


@router.put("/{user_id}")
async def update_user(
    user_id: int,
    user: UserUpdate,
    note: Annotated[str, Body()],
    current_user: User = Depends(get_current_user),
) -> User:
    raise NotImplementedError


@router.patch("/{user_id}/role")
def set_role(user_id: int, role: Annotated[Role, Body(embed=True)]) -> User:
    raise NotImplementedError


@router.delete("/{user_id}", status_code=204)
def delete_user(user_id: int, token: str = Depends(oauth2_scheme)) -> None:
    return None
