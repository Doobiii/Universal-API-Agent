from datetime import datetime
from decimal import Decimal
from enum import Enum, IntEnum
from typing import Annotated, Any, Generic, Literal, Optional, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, HttpUrl


class Role(str, Enum):
    admin = "admin"
    user = "user"


class Priority(IntEnum):
    low = 1
    high = 2


class Address(BaseModel):
    street: str
    city: str
    zip_code: str = Field(alias="zipCode", pattern=r"^\d{5}$")


class UserBase(BaseModel):
    """Fields shared by all user models."""

    email: EmailStr
    full_name: Optional[str] = None
    role: Role = Role.user


class UserCreate(UserBase):
    password: str = Field(..., min_length=8, description="Plain password")
    addresses: list[Address] = []


class UserUpdate(BaseModel):
    email: EmailStr | None = None
    full_name: str | None = None


class User(UserBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    friends: list["User"] = []
    manager: Optional["User"] = None
    tags: set[str] = set()
    meta: dict[str, Any] = {}


class Item(BaseModel):
    id: UUID | None = None
    name: Annotated[str, Field(max_length=50, examples=["Hammer"])]
    price: Decimal = Field(gt=0)
    priority: Priority = Priority.low
    kind: Literal["tool", "toy"] = "tool"
    dims: tuple[float, float] | None = None
    website: HttpUrl | None = None
    owner: User | None = None


T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]
    total: int


class Message(BaseModel):
    detail: str
