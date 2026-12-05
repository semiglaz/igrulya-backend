from datetime import datetime, timezone
import logging
from pathlib import Path
import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_deps import require_permission
from app.core.config import settings
from app.db import get_db
from app.models.entities import FiscalReceipt, Order, OrderItem, OrderStatus, Payment, PaymentStatus, OrderStatusHistory
from app.services.yookassa import YooKassaClient
from app.services.yookassa_receipts import build_prepayment_offset_receipt
from app.services.loyalty import award_order_cashback
from app.services.referrals import reward_referral_after_completed_order
from app.services.email import send_email

router = APIRouter(prefix="/admin/orders", tags=["admin-fulfillment"])
log = logging.getLogger("igrulya.fulfillment")

async def _send_return_memo(order: Order, db: AsyncSession) -> bool:
    if not order.customer_email_snapshot or order.return_memo_email_sent_at is not None:
        return False
    memo_path = Path(__file__).resolve().parents[1] / "static" / "return-memo.pdf"
    if not memo_path.is_file():
        log.error("Return memo PDF missing: %s", memo_path)
        return False
    try:
        await send_email(
            order.customer_email_snapshot,
            f"Памятка о возврате товара — заказ {order.order_number}",
            f"Здравствуйте!\n\nВо вложении памятка о порядке и сроках возврата товара по заказу {order.order_number}. Сохраните её для обращения по вопросам возврата.\n\nИГРУЛЯ",
            attachments=[("Памятка_о_возврате_товара.pdf", memo_path.read_bytes(), "application/pdf")],
        )
        order.return_memo_email_sent_at = datetime.now(timezone.utc)
        await db.commit()
        return True
    except Exception:
        log.exception("Could not email return memo for order %s", order.order_number)
        return False


@router.post("/{order_id}/confirm-delivery", dependencies=[Depends(require_permission("orders.fulfill"))])
async def confirm_delivery_and_close_prepayment(order_id: str, db: AsyncSession = Depends(get_db)):
    """Call only after the buyer actually receives the goods, not on carrier handover."""
    try: parsed_id = uuid.UUID(order_id)
    except ValueError: raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    order = await db.scalar(select(Order).where(Order.id == parsed_id).with_for_update())
    if order is None: raise HTTPException(status_code=404, detail="Заказ не найден")
    if order.payment_status != PaymentStatus.SUCCEEDED: raise HTTPException(status_code=409, detail="Нельзя закрыть предоплату: заказ не оплачен")
    if order.status in (OrderStatus.CANCELLED, OrderStatus.WAITING_RESTOCK): raise HTTPException(status_code=409, detail="Нельзя подтвердить выдачу отменённого или ожидающего пополнения заказа")
    if not settings.yookassa_receipts_enabled: raise HTTPException(status_code=503, detail="Фискализация через ЮKassa отключена")
    payment = await db.scalar(select(Payment).where(Payment.order_id == order.id, Payment.provider == "yookassa", Payment.status == PaymentStatus.SUCCEEDED).order_by(Payment.created_at.desc()).with_for_update())
    if payment is None or not payment.provider_payment_id: raise HTTPException(status_code=409, detail="Не найден успешный платёж ЮKassa")
    existing = await db.scalar(select(FiscalReceipt).where(FiscalReceipt.payment_id == payment.id, FiscalReceipt.receipt_type == "prepayment_offset").with_for_update())
    if existing and existing.provider_receipt_id and existing.status in ("pending", "succeeded"):
        if order.status != OrderStatus.COMPLETED:
            old=order.status.value; order.status=OrderStatus.COMPLETED
            db.add(OrderStatusHistory(order_id=order.id, old_status=old, new_status=OrderStatus.COMPLETED.value, comment="Покупатель получил заказ; чек зачёта предоплаты уже отправлен"))
        await award_order_cashback(db, order)
        await reward_referral_after_completed_order(db, order)
        await db.commit()
        memo_sent = await _send_return_memo(order, db)
        return {"order_id":str(order.id),"order_status":order.status.value,"receipt_id":existing.provider_receipt_id,"receipt_status":existing.status,"reused":True,"return_memo_email_sent":memo_sent}
    if payment.status == PaymentStatus.PARTIALLY_REFUNDED: raise HTTPException(status_code=409, detail="Заказ с частичным возвратом требует отдельной сверки состава чека")
    items=(await db.execute(select(OrderItem).where(OrderItem.order_id==order.id).order_by(OrderItem.id))).scalars().all()
    email=order.customer_email_snapshot
    if not email: raise HTTPException(status_code=422, detail="В заказе отсутствует email для отправки фискального чека")
    try: payload=build_prepayment_offset_receipt(order,items,email,payment.amount)
    except ValueError as exc: raise HTTPException(status_code=409, detail=str(exc))
    payload["payment_id"]=payment.provider_payment_id
    if existing is None:
        key=str(uuid.uuid4()); existing=FiscalReceipt(payment_id=payment.id,provider="yookassa",receipt_type="prepayment_offset",status="pending",idempotency_key=key,payload={"request":payload}); db.add(existing); await db.flush()
    else:
        key=existing.idempotency_key or str(uuid.uuid4()); existing.idempotency_key=key; existing.status="pending"; existing.payload={"request":payload}
    old=order.status.value; order.status=OrderStatus.COMPLETED
    if old != OrderStatus.COMPLETED.value:
        db.add(OrderStatusHistory(order_id=order.id,old_status=old,new_status=OrderStatus.COMPLETED.value,comment="Покупатель фактически получил заказ; отправлен чек зачёта предоплаты в ЮKassa"))
    await award_order_cashback(db, order)
    await reward_referral_after_completed_order(db, order)
    await db.commit(); await db.refresh(existing)
    result=await YooKassaClient().create_receipt(payload=payload,idempotence_key=key)
    existing.provider_receipt_id=result.get("id"); existing.status=result.get("status","pending"); existing.receipt_url=result.get("receipt_url")
    existing.fiscal_document_number=result.get("fiscal_document_number"); existing.fiscal_sign=result.get("fiscal_sign"); existing.fiscal_storage_number=result.get("fiscal_storage_number")
    existing.payload={"request":payload,"response":result}; await db.commit()
    memo_sent = await _send_return_memo(order, db)
    return {"order_id":str(order.id),"order_status":order.status.value,"receipt_id":existing.provider_receipt_id,"receipt_status":existing.status,"reused":False,"return_memo_email_sent":memo_sent}

@router.get("/{order_id}/fiscal-receipts", dependencies=[Depends(require_permission("fiscal.read"))])
async def list_order_fiscal_receipts(order_id: str, db: AsyncSession = Depends(get_db)):
    try: oid=uuid.UUID(order_id)
    except ValueError: raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    if await db.get(Order,oid) is None: raise HTTPException(status_code=404,detail="Заказ не найден")
    rows=(await db.execute(select(FiscalReceipt).join(Payment,Payment.id==FiscalReceipt.payment_id).where(Payment.order_id==oid).order_by(FiscalReceipt.created_at))).scalars().all()
    return [{"id":str(r.id),"provider":r.provider,"receipt_type":r.receipt_type,"status":r.status,"provider_receipt_id":r.provider_receipt_id,"receipt_url":r.receipt_url,"created_at":r.created_at.isoformat()} for r in rows]

@router.post("/{order_id}/fiscal-receipts/{receipt_id}/refresh", dependencies=[Depends(require_permission("fiscal.read"))])
async def refresh_fiscal_receipt(order_id: str, receipt_id: str, db: AsyncSession = Depends(get_db)):
    try: oid=uuid.UUID(order_id); rid=uuid.UUID(receipt_id)
    except ValueError: raise HTTPException(status_code=422,detail="Некорректный идентификатор")
    row=await db.scalar(select(FiscalReceipt).join(Payment,Payment.id==FiscalReceipt.payment_id).where(FiscalReceipt.id==rid,Payment.order_id==oid).with_for_update())
    if row is None: raise HTTPException(status_code=404,detail="Чек не найден")
    if not row.provider_receipt_id: raise HTTPException(status_code=409,detail="ЮKassa ещё не вернула идентификатор чека")
    result=await YooKassaClient().get_receipt(row.provider_receipt_id); row.status=result.get("status",row.status); row.receipt_url=result.get("receipt_url") or row.receipt_url
    row.fiscal_document_number=result.get("fiscal_document_number") or row.fiscal_document_number; row.fiscal_sign=result.get("fiscal_sign") or row.fiscal_sign; row.fiscal_storage_number=result.get("fiscal_storage_number") or row.fiscal_storage_number
    row.payload={**(row.payload or {}),"last_status_response":result}; await db.commit()
    return {"receipt_id":row.provider_receipt_id,"status":row.status,"receipt_url":row.receipt_url}


@router.post("/{order_id}/send-return-memo", dependencies=[Depends(require_permission("orders.fulfill"))])
async def resend_return_memo(order_id: str, db: AsyncSession = Depends(get_db)):
    try: oid = uuid.UUID(order_id)
    except ValueError: raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    order = await db.scalar(select(Order).where(Order.id == oid).with_for_update())
    if order is None: raise HTTPException(status_code=404, detail="Заказ не найден")
    if order.status != OrderStatus.COMPLETED: raise HTTPException(status_code=409, detail="Памятку можно отправить после подтверждения получения товара")
    if order.return_memo_email_sent_at is not None: return {"sent": True, "already_sent": True}
    sent = await _send_return_memo(order, db)
    if not sent: raise HTTPException(status_code=503, detail="Не удалось отправить памятку. Проверьте email и SMTP")
    return {"sent": True, "already_sent": False}
