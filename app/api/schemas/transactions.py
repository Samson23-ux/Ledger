from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.api.models.enum import ChannelEnum, CurrencyEnum, TransactionStatus


class TransactionBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    idempotency_key: str
    user_id: UUID
    wallet_id: UUID
    paystack_reference: str | None = None
    amount: Decimal
    channel: ChannelEnum
    created_at: datetime


class TransactionCreate(TransactionBase):
    authorization_code: str | None = None
    status: TransactionStatus = TransactionStatus.PENDING


class TransactionInDB(TransactionBase):
    currency: CurrencyEnum
    status: TransactionStatus
    gateway_response: str | None = None
    authorization_code: str | None = None
    bank_transfer_account_number: str | None = None
    card_expires_at: datetime | None = None
    paid_at: datetime | None = None
    wallet_credited: bool
    updated_at: datetime


class TransactionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    idempotency_key: str
    user_id: UUID
    wallet_id: UUID
    paystack_reference: str | None = None
    amount: Decimal = Field(max_digits=10, decimal_places=2)
    channel: ChannelEnum
    status: TransactionStatus
    status: TransactionStatus
    gateway_response: str | None = None
    authorization_code: str | None = None
    bank_transfer_account_number: str | None = None
    card_expires_at: datetime | None = None
    paid_at: datetime | None = None
    wallet_credited: bool | None = None
    created_at: datetime
    updated_at: datetime | None = None
