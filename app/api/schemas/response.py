from typing import Generic, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


class SuccessResponse(BaseModel, Generic[T]):
    status: str = "success"
    message: str | None = None
    data: T | list[T] | None = None


class AllSuccessResponse(SuccessResponse):
    cursor: str | None
