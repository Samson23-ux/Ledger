from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.api.models.enum import OutBoxEnum


class OutBoxBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    event_type: str
    payload: dict


class OutBoxCreate(OutBoxBase):
    pass


class OutBoxInDB(OutBoxBase):
    status: OutBoxEnum
    created_at: datetime
    processed_at: datetime


class OutBoxUpdate(BaseModel):
    status: OutBoxEnum | None = None
    processed_at: datetime | None = None
