"""Idempotent automatic YooKassa refunds triggered by order cancellation."""
from decimal import Decimal
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import (
    AuditLog, FiscalReceipt, Order, OrderStatus, Payment, PaymentStatus, Refund,
)
from app.services.loyalty import reverse_order_cashback
from app.services.yookassa import YooKassaClient


ACTIVE_REFUND_STATUSES = ("pending", "processing", "succeeded")


async def auto_refund_cancelled_order_payment(
    db: AsyncSession,
    order: Order,
    payment: Payment,
    *,
    reason: str = "Автоматический возврат при отмене заказа",
) -> dict | None:
    """Refund the remaining captured amount once; pending payments are reconciled first.

    The local refund row and idempotency key are committed before the provider call.
    A timeout therefore cannot cause a second refund with a new key.
    """
    if order.status != OrderStatus.CANCELLED or payment.provider != "yookassa" or not payment.provider_payment_id:
        return None

    client = YooKassaClient()

    # Cancellation may race with a successful payment notification. Query the provider
    # before deciding that there is nothing to refund.
    if payment.status == PaymentStatus.PENDING:
        try:
            provider_payment = await client.get_payment(payment.provider_payment_id)
        except Exception:
            return None
        provider_status = provider_payment.get("status")
        provider_amount = (provider_payment.get("amount") or {}).get("value")
        provider_currency = (provider_payment.get("amount") or {}).get("currency")
        if (provider_amount is None or Decimal(str(provider_amount)) != payment.amount
                or provider_currency != payment.currency):
            return None
        payment.raw_response = provider_payment
        if provider_status == "succeeded":
            payment.status = PaymentStatus.SUCCEEDED
            order.payment_status = PaymentStatus.SUCCEEDED
        elif provider_status == "waiting_for_capture":
            try:
                cancelled_payment = await client.cancel_payment(
                    payment_id=payment.provider_payment_id,
                    idempotence_key=f"cancel-on-order-cancel-{payment.id}",
                )
            except Exception:
                return None
            payment.raw_response = cancelled_payment
            payment.status = PaymentStatus.CANCELED
            if order.payment_status != PaymentStatus.SUCCEEDED:
                order.payment_status = PaymentStatus.CANCELED
            await db.commit()
            return None
        elif provider_status == "canceled":
            payment.status = PaymentStatus.CANCELED
            if order.payment_status != PaymentStatus.SUCCEEDED:
                order.payment_status = PaymentStatus.CANCELED
            await db.commit()
            return None
        else:
            # A pending payment can still succeed later; its webhook/return check
            # will invoke this routine again after the provider confirms success.
            await db.commit()
            return None

    if payment.status not in (PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED):
        return None

    active_refunds = (await db.execute(
        select(Refund).where(
            Refund.payment_id == payment.id,
            Refund.status.in_(ACTIVE_REFUND_STATUSES),
        ).order_by(Refund.created_at.desc())
    )).scalars().all()
    existing_auto = next((row for row in active_refunds
                         if isinstance(row.request_payload, dict)
                         and row.request_payload.get("automatic") is True), None)
    if existing_auto is not None:
        return {
            "local_refund_id": str(existing_auto.id),
            "refund_id": existing_auto.provider_refund_id,
            "status": existing_auto.status,
            "amount": str(existing_auto.amount),
        }

    already_refunded = await db.scalar(select(func.coalesce(func.sum(Refund.amount), 0)).where(
        Refund.payment_id == payment.id,
        Refund.status.in_(ACTIVE_REFUND_STATUSES),
    ))
    remaining = (payment.amount - Decimal(str(already_refunded or 0))).quantize(Decimal("0.01"))
    if remaining <= 0:
        return None

    idem = str(uuid.uuid4())
    refund = Refund(
        payment_id=payment.id,
        amount=remaining,
        status="processing",
        reason=reason[:1000],
        idempotency_key=idem,
        request_payload={"automatic": True, "trigger": "order_cancelled", "items": "all"},
    )
    db.add(refund)
    await db.flush()
    db.add(AuditLog(
        actor_user_id=None,
        action="refund.automatic_created",
        entity_type="refund",
        entity_id=refund.id,
        details={
            "order_id": str(order.id), "order_number": order.order_number,
            "payment_id": str(payment.id), "provider_payment_id": payment.provider_payment_id,
            "amount": str(remaining), "currency": payment.currency,
            "trigger": "order_cancelled",
        },
    ))
    await db.commit()
    await db.refresh(refund)

    try:
        provider_refund = await client.create_refund(
            payment_id=payment.provider_payment_id,
            amount=remaining,
            currency=payment.currency,
            idempotence_key=idem,
            description=f"Автоматический возврат за отменённый заказ {order.order_number}",
        )
    except Exception as exc:
        # Keep processing and the same idempotency key: provider may have accepted
        # the request even if the response was lost. Never retry with a fresh key.
        refund.status = "processing"
        refund.raw_response = {"request_error": type(exc).__name__, "reconcile_required": True}
        await db.commit()
        return {
            "local_refund_id": str(refund.id), "refund_id": None,
            "status": refund.status, "amount": str(refund.amount),
            "reconcile_required": True,
        }

    refund.provider_refund_id = provider_refund.get("id")
    refund.status = provider_refund.get("status", "pending")
    refund.raw_response = provider_refund
    receipt_status = provider_refund.get("receipt_registration")
    if receipt_status:
        db.add(FiscalReceipt(
            payment_id=payment.id,
            provider="yookassa",
            receipt_type="income_return",
            status=receipt_status,
            payload={"refund_id": provider_refund.get("id"), "refund_response": provider_refund},
        ))
    if refund.status == "succeeded":
        await db.flush()
        total_succeeded = await db.scalar(select(func.coalesce(func.sum(Refund.amount), 0)).where(
            Refund.payment_id == payment.id, Refund.status == "succeeded"
        ))
        payment.status = (
            PaymentStatus.REFUNDED
            if Decimal(str(total_succeeded or 0)) >= payment.amount
            else PaymentStatus.PARTIALLY_REFUNDED
        )
        order.payment_status = payment.status
        await reverse_order_cashback(db, payment, refund)
    await db.commit()
    return {
        "local_refund_id": str(refund.id), "refund_id": refund.provider_refund_id,
        "status": refund.status, "amount": str(refund.amount),
    }
