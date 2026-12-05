from datetime import date, datetime
from decimal import Decimal
from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import select, func, distinct
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.api.admin_deps import require_permission
from app.models.entities import Payment, PaymentStatus, Refund, FiscalReceipt, Order
from app.services.finance_reporting import STORE_TZ, finance_period_bounds

router = APIRouter(prefix="/admin/finance", tags=["admin-finance"])
async def _collect(db: AsyncSession, start: datetime, end: datetime, currency: str):
    payments = (await db.execute(
        select(Payment, Order.order_number).join(Order, Order.id == Payment.order_id)
        .where(Payment.status == PaymentStatus.SUCCEEDED, Payment.currency == currency, Payment.created_at >= start, Payment.created_at < end)
        .order_by(Payment.created_at)
    )).all()
    refunds = (await db.execute(
        select(Refund, Payment.provider, Payment.currency, Order.order_number)
        .join(Payment, Payment.id == Refund.payment_id).join(Order, Order.id == Payment.order_id)
        .where(Refund.status == "succeeded", Payment.currency == currency, Refund.created_at >= start, Refund.created_at < end)
        .order_by(Refund.created_at)
    )).all()
    receipts = (await db.execute(
        select(FiscalReceipt.status, FiscalReceipt.receipt_type, func.count(FiscalReceipt.id))
        .join(Payment, Payment.id == FiscalReceipt.payment_id)
        .where(Payment.currency == currency, Payment.created_at >= start, Payment.created_at < end)
        .group_by(FiscalReceipt.status, FiscalReceipt.receipt_type)
    )).all()
    return payments, refunds, receipts


@router.get("/summary", dependencies=[Depends(require_permission("finance.read"))])
async def finance_summary(
    date_from: date = Query(...), date_to: date = Query(...),
    currency: str = Query(default="RUB", min_length=3, max_length=3, pattern="^[A-Z]{3}$"),
    db: AsyncSession = Depends(get_db),
):
    start, end = finance_period_bounds(date_from, date_to)
    payments, refunds, receipts = await _collect(db, start, end, currency)
    gross = sum((p.amount for p, _ in payments), Decimal("0.00"))
    refund_total = sum((r.amount for r, _, _, _ in refunds), Decimal("0.00"))
    by_provider: dict[str, Decimal] = {}
    daily: dict[str, Decimal] = {}
    for payment, _ in payments:
        by_provider[payment.provider] = by_provider.get(payment.provider, Decimal("0.00")) + payment.amount
        key = payment.created_at.astimezone(STORE_TZ).date().isoformat()
        daily[key] = daily.get(key, Decimal("0.00")) + payment.amount
    receipt_rows = [{"status": status, "type": receipt_type, "count": count} for status, receipt_type, count in receipts]
    return {
        "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
        "currency": currency,
        "gross_payments": str(gross), "successful_payments_count": len(payments),
        "paid_orders_count": len({str(p.order_id) for p, _ in payments}),
        "refunds_total": str(refund_total), "successful_refunds_count": len(refunds),
        "net_received": str(gross - refund_total),
        "by_provider": [{"provider": key, "amount": str(value)} for key, value in sorted(by_provider.items())],
        "daily": [{"date": key, "amount": str(value)} for key, value in sorted(daily.items())],
        "receipts": receipt_rows,
        "limitations": [
            "Платежи учитываются по created_at локальной записи платежа, а не по точному времени подтверждения ЮKassa; календарные границы периода — Екатеринбург (Asia/Yekaterinburg).",
            "Возвраты учитываются по created_at локальной записи возврата и только при status=succeeded.",
            "Чистые поступления = успешные платежи минус успешные возвраты; это не бухгалтерская прибыль и не банковская сверка.",
            "Расходы, себестоимость, комиссии эквайринга и налоги в расчёт не включены.",
        ],
    }


@router.get("/export.xlsx", dependencies=[Depends(require_permission("finance.read"))])
async def export_finance_xlsx(
    date_from: date = Query(...), date_to: date = Query(...),
    currency: str = Query(default="RUB", min_length=3, max_length=3, pattern="^[A-Z]{3}$"),
    db: AsyncSession = Depends(get_db),
):
    start, end = finance_period_bounds(date_from, date_to)
    payments, refunds, receipts = await _collect(db, start, end, currency)
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise HTTPException(status_code=503, detail="Для экспорта XLSX установите зависимость openpyxl")
    wb = Workbook()
    ws = wb.active
    ws.title = "Платежи и возвраты"
    ws.append(["Тип операции", "Дата записи (Екатеринбург)", "Номер заказа", "Провайдер", "Статус", "Сумма", "Валюта", "Внешний ID", "Комментарий"])
    for payment, order_number in payments:
        ws.append(["Платёж", payment.created_at.astimezone(STORE_TZ).replace(tzinfo=None), order_number, payment.provider,
                   payment.status.value, float(payment.amount), payment.currency,
                   payment.provider_payment_id, "Успешный платёж"])
    for refund, provider, currency, order_number in refunds:
        ws.append(["Возврат", refund.created_at.astimezone(STORE_TZ).replace(tzinfo=None), order_number, provider,
                   refund.status, -float(refund.amount), currency,
                   refund.provider_refund_id, refund.reason])
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="263B59")
        cell.alignment = Alignment(horizontal="center")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    widths = [18, 23, 20, 18, 18, 15, 12, 32, 45]
    for idx, width in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    for row in ws.iter_rows(min_row=2, min_col=6, max_col=6):
        row[0].number_format = '#,##0.00'
    summary = wb.create_sheet("Сводка")
    gross = sum((p.amount for p, _ in payments), Decimal("0.00"))
    refunded = sum((r.amount for r, _, _, _ in refunds), Decimal("0.00"))
    summary.append(["Показатель", "Значение"])
    summary.append(["Период с", date_from.isoformat()])
    summary.append(["Период по", date_to.isoformat()])
    summary.append(["Успешные платежи", float(gross)])
    summary.append(["Количество успешных платежей", len(payments)])
    summary.append(["Оплаченные заказы (уникальные)", len({str(p.order_id) for p, _ in payments})])
    summary.append(["Успешные возвраты", float(refunded)])
    summary.append(["Количество успешных возвратов", len(refunds)])
    summary.append(["Чистые поступления", float(gross - refunded)])
    summary.append(["Примечание", "Не является бухгалтерской прибылью или банковской сверкой. Комиссии, налоги и расходы не учтены."])
    for cell in summary[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="263B59")
    summary.column_dimensions["A"].width = 38
    summary.column_dimensions["B"].width = 100
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    filename = f"igrulya-finance-{date_from.isoformat()}-{date_to.isoformat()}.xlsx"
    return StreamingResponse(buffer, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})
