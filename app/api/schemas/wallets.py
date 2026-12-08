from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.api.models.enum import ChannelEnum, CurrencyEnum


class WalletBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: UUID


class WalletCreate(WalletBase):
    balance: Decimal
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
    )


class WalletFund(BaseModel):
    channel: ChannelEnum
    amount: Decimal = Field(decimal_places=2, max_digits=10)


class WalletResponse(WalletBase):
    id: UUID
    balance: Decimal
    currency: CurrencyEnum
    created_at: datetime
    updated_at: datetime | None = None
