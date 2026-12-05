import uuid
from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from app.db import get_db
from app.api.admin_deps import require_permission
from app.models.entities import Refund, Payment, PaymentStatus, Order, OrderItem, FiscalReceipt

router = APIRouter(prefix="/admin/refunds", tags=["admin-refunds"])

@router.get("", dependencies=[Depends(require_permission("refunds.read"))])
async def list_refunds(
    q: str | None = Query(default=None, max_length=100),
    status: str | None = Query(default=None, max_length=30),
    page: int = Query(default=1, ge=1), page_size: int = Query(default=25, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Refund, Payment, Order).join(Payment, Payment.id == Refund.payment_id).join(Order, Order.id == Payment.order_id)
    if status:
        stmt = stmt.where(Refund.status == status)
    if q:
        term = f"%{q.strip()}%"
        stmt = stmt.where((Order.order_number.ilike(term)) | (Refund.provider_refund_id.ilike(term)) | (Payment.provider_payment_id.ilike(term)))
    total = await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = (await db.execute(stmt.order_by(Refund.created_at.desc()).offset((page-1)*page_size).limit(page_size))).all()
    items=[]
    for refund, payment, order in rows:
        receipts=(await db.execute(select(FiscalReceipt).where(FiscalReceipt.payment_id==payment.id, FiscalReceipt.receipt_type=="income_return").order_by(FiscalReceipt.created_at.desc()))).scalars().all()
        receipt=next((r for r in receipts if (r.payload or {}).get("refund_id")==refund.provider_refund_id), None)
        items.append({"id":str(refund.id),"provider_refund_id":refund.provider_refund_id,"payment_id":str(payment.id),"provider_payment_id":payment.provider_payment_id,"provider":payment.provider,"order_id":str(order.id),"order_number":order.order_number,"customer_name":order.customer_name_snapshot,"customer_phone":order.customer_phone_snapshot,"amount":str(refund.amount),"currency":payment.currency,"status":refund.status,"reason":refund.reason,"created_at":refund.created_at.isoformat(),"receipt":{"status":receipt.status,"url":receipt.receipt_url,"created_at":receipt.created_at.isoformat()} if receipt else None})
    return {"items":items,"page":page,"page_size":page_size,"total":total}

@router.get("/eligible-payments", dependencies=[Depends(require_permission("refunds.create"))])
async def eligible_refund_payments(db: AsyncSession = Depends(get_db)):
    rows=(await db.execute(select(Payment,Order).join(Order,Order.id==Payment.order_id).where(Payment.provider=="yookassa",Payment.provider_payment_id.is_not(None),Payment.status.in_([PaymentStatus.SUCCEEDED,PaymentStatus.PARTIALLY_REFUNDED])).order_by(Payment.created_at.desc()).limit(200))).all()
    result=[]
    for payment,order in rows:
        reserved=await db.scalar(select(func.coalesce(func.sum(Refund.amount),0)).where(Refund.payment_id==payment.id,Refund.status.in_(["pending","processing","succeeded"])))
        remaining=payment.amount-Decimal(str(reserved or 0))
        if remaining<=0: continue
        items=(await db.execute(select(OrderItem).where(OrderItem.order_id==order.id).order_by(OrderItem.created_at))).scalars().all()
        refunds=(await db.execute(select(Refund).where(Refund.payment_id==payment.id,Refund.status.in_(["pending","processing","succeeded"])))) .scalars().all()
        returned={}
        for refund in refunds:
            for row in (refund.request_payload or {}).get("items",[]) if isinstance((refund.request_payload or {}).get("items"),list) else []:
                key=row.get("order_item_id")
                if key: returned[key]=returned.get(key,0)+int(row.get("quantity",0))
        result.append({"payment_id":str(payment.id),"provider_payment_id":payment.provider_payment_id,"order_number":order.order_number,"amount":str(payment.amount),"currency":payment.currency,"refunded_or_pending":str(payment.amount-remaining),"remaining":str(remaining),"customer_email":order.customer_email_snapshot,"items":[{"order_item_id":str(i.id),"name":i.product_name_snapshot,"article":i.article_snapshot,"unit_price":str(i.unit_price),"purchased_quantity":i.quantity,"already_returned_quantity":returned.get(str(i.id),0),"available_quantity":max(0,i.quantity-returned.get(str(i.id),0))} for i in items]})
    return result
