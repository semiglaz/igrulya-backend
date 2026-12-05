"""Provider-neutral fiscalization boundary.

This module deliberately does not send fiscal data anywhere. Select and configure
an actual online-cash-register provider before enabling receipt creation.
"""
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, Literal

ReceiptKind = Literal["income", "income_return"]

@dataclass(frozen=True)
class FiscalItem:
    description: str
    quantity: Decimal
    unit_price: Decimal
    vat_code: int
    payment_mode: str
    payment_subject: str

@dataclass(frozen=True)
class FiscalReceiptRequest:
    kind: ReceiptKind
    order_number: str
    payment_id: str
    amount: Decimal
    currency: str
    customer_email: str | None
    customer_phone: str | None
    items: tuple[FiscalItem, ...]
    taxation_system: str

@dataclass(frozen=True)
class FiscalReceiptResult:
    provider_receipt_id: str
    status: str
    receipt_url: str | None = None
    fiscal_document_number: str | None = None
    fiscal_sign: str | None = None
    fiscal_storage_number: str | None = None
    raw_response: dict | None = None

class FiscalProvider(Protocol):
    async def create_receipt(self, request: FiscalReceiptRequest, *, idempotency_key: str) -> FiscalReceiptResult: ...
    async def get_receipt(self, provider_receipt_id: str) -> FiscalReceiptResult: ...

class FiscalProviderNotConfigured(RuntimeError):
    pass

class FiscalizationService:
    """Thin orchestrator; concrete provider adapter is injected by deployment config."""
    def __init__(self, provider: FiscalProvider | None = None):
        self.provider = provider

    async def create(self, request: FiscalReceiptRequest, *, idempotency_key: str) -> FiscalReceiptResult:
        if self.provider is None:
            raise FiscalProviderNotConfigured(
                "Провайдер онлайн-кассы не выбран. Фискализация не отправлена."
            )
        return await self.provider.create_receipt(request, idempotency_key=idempotency_key)
