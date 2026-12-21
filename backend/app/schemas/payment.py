from pydantic import BaseModel, ConfigDict, Field


class PaymentCreate(BaseModel):
    order_id: str


class MockCompleteRequest(BaseModel):
    payment_id: str
    delay_seconds: int = Field(default=0, ge=0, le=5)


class WebhookPayload(BaseModel):
    event: str = Field(pattern="^(payment.succeeded|payment.failed)$")
    payment_id: str = Field(min_length=1, max_length=64)
    provider_transaction_id: str = Field(min_length=1, max_length=64)
    amount_taka: int
    failure_reason: str | None = Field(default=None, max_length=255)


class PaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    order_id: str
    provider: str
    provider_transaction_id: str
    amount_taka: int
    status: str
    failure_reason: str | None = None
    verified_at: str | None = None
