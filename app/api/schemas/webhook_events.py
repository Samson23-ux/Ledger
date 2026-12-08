from uuid import UUID

from pydantic import BaseModel, ConfigDict


class WebhookEventBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    paystack_data_id: int | None = None
    paystack_reference: str | None = None
    event_type: str
    payload: dict
    signature_verified: bool


class WebhookEventCreate(WebhookEventBase):
    pass
