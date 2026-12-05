from decimal import Decimal
import httpx
from fastapi import HTTPException
from app.core.config import settings

class YooKassaClient:
    def __init__(self):
        if not settings.yookassa_shop_id or not settings.yookassa_secret_key:
            raise HTTPException(status_code=503, detail="ЮKassa не настроена: отсутствуют учётные данные")
        self.base_url = settings.yookassa_api_url.rstrip("/")
        self.auth = (settings.yookassa_shop_id, settings.yookassa_secret_key)
        self.timeout = settings.yookassa_timeout_seconds

    async def create_payment(
        self,
        *,
        amount: Decimal,
        currency: str,
        description: str,
        return_url: str,
        idempotence_key: str,
        order_id: str,
        order_number: str,
        receipt: dict | None = None,
    ) -> dict:
        body = {
            "amount": {"value": f"{amount:.2f}", "currency": currency},
            "capture": True,
            "confirmation": {"type": "redirect", "return_url": return_url},
            "description": description[:128],
            "metadata": {"order_id": order_id, "order_number": order_number},
        }
        if receipt is not None:
            body["receipt"] = receipt
        async with httpx.AsyncClient(timeout=self.timeout, auth=self.auth) as client:
            response = await client.post(
                f"{self.base_url}/payments",
                json=body,
                headers={"Idempotence-Key": idempotence_key},
            )
        if response.status_code >= 400:
            # Do not expose provider response or credentials to a public client.
            raise HTTPException(status_code=502, detail="ЮKassa не смогла создать платёж")
        return response.json()

    async def get_payment(self, payment_id: str) -> dict:
        async with httpx.AsyncClient(timeout=self.timeout, auth=self.auth) as client:
            response = await client.get(f"{self.base_url}/payments/{payment_id}")
        if response.status_code >= 400:
            raise HTTPException(status_code=502, detail="Не удалось проверить платёж в ЮKassa")
        return response.json()

    async def cancel_payment(self, *, payment_id: str, idempotence_key: str) -> dict:
        """Cancel an authorized, not-yet-captured payment."""
        async with httpx.AsyncClient(timeout=self.timeout, auth=self.auth) as client:
            response = await client.post(
                f"{self.base_url}/payments/{payment_id}/cancel",
                json={},
                headers={"Idempotence-Key": idempotence_key},
            )
        if response.status_code >= 400:
            raise HTTPException(status_code=502, detail="ЮKassa не смогла отменить авторизованный платёж")
        return response.json()

    async def create_refund(
        self,
        *,
        payment_id: str,
        amount: Decimal,
        currency: str,
        idempotence_key: str,
        description: str,
        receipt: dict | None = None,
    ) -> dict:
        body = {
            "payment_id": payment_id,
            "amount": {"value": f"{amount:.2f}", "currency": currency},
            "description": description[:128],
        }
        if receipt is not None:
            body["receipt"] = receipt
        async with httpx.AsyncClient(timeout=self.timeout, auth=self.auth) as client:
            response = await client.post(
                f"{self.base_url}/refunds",
                json=body,
                headers={"Idempotence-Key": idempotence_key},
            )
        if response.status_code >= 400:
            raise HTTPException(status_code=502, detail="ЮKassa не смогла создать возврат")
        return response.json()

    async def get_refund(self, refund_id: str) -> dict:
        async with httpx.AsyncClient(timeout=self.timeout, auth=self.auth) as client:
            response = await client.get(f"{self.base_url}/refunds/{refund_id}")
        if response.status_code >= 400:
            raise HTTPException(status_code=502, detail="Не удалось проверить возврат в ЮKassa")
        return response.json()


    async def create_receipt(self, *, payload: dict, idempotence_key: str) -> dict:
        async with httpx.AsyncClient(timeout=self.timeout, auth=self.auth) as client:
            response = await client.post(f"{self.base_url}/receipts", json=payload, headers={"Idempotence-Key": idempotence_key})
        if response.status_code >= 400:
            raise HTTPException(status_code=502, detail="ЮKassa не смогла создать чек зачёта предоплаты")
        return response.json()

    async def get_receipt(self, receipt_id: str) -> dict:
        async with httpx.AsyncClient(timeout=self.timeout, auth=self.auth) as client:
            response = await client.get(f"{self.base_url}/receipts/{receipt_id}")
        if response.status_code >= 400:
            raise HTTPException(status_code=502, detail="Не удалось получить статус чека в ЮKassa")
        return response.json()
