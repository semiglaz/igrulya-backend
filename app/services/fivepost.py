import asyncio
import base64
import json
import time
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from app.core.config import settings


class FivePostClient:
    """5Post partner API v7.33 client with cached JWT and request throttling."""

    _token: str | None = None
    _token_expires_at: float = 0
    _lock = asyncio.Lock()

    # Pickup-point request throttle (per Python process).
    _pickup_lock = asyncio.Lock()
    _last_pickup_request_at: float = 0.0
    _pickup_request_interval: float = 0.5

    def __init__(self) -> None:
        if not settings.fivepost_api_key:
            raise HTTPException(
                status_code=503,
                detail="Не настроен FIVEPOST_API_KEY",
            )
        self.base_url = settings.fivepost_api_base_url.rstrip("/")
        self.timeout = settings.fivepost_timeout_seconds

    async def _get_token(self, force: bool = False) -> str:
        async with self._lock:
            if (
                not force
                and self._token
                and time.time() < self._token_expires_at - 300
            ):
                return self._token

            url = f"{self.base_url}/jwt-generate-claims/rs256/1"
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.post(
                        url,
                        params={"apikey": settings.fivepost_api_key},
                        data={"subject": "OpenAPI", "audience": "A122019!"},
                        headers={
                            "Content-Type": "application/x-www-form-urlencoded"
                        },
                    )
                    response.raise_for_status()
                    data = response.json()
            except httpx.HTTPStatusError as exc:
                body = exc.response.text[:1500]
                api_key = settings.fivepost_api_key
                if api_key:
                    body = body.replace(api_key, "[REDACTED]")
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"Ошибка авторизации 5Post HTTP "
                        f"{exc.response.status_code}: {body}"
                    ),
                ) from exc
            except (httpx.HTTPError, ValueError) as exc:
                raise HTTPException(
                    status_code=502,
                    detail=f"Ошибка соединения 5Post: {type(exc).__name__}",
                ) from exc

            token = data.get("jwt")
            if not token:
                raise HTTPException(
                    status_code=502,
                    detail="5Post не вернул JWT",
                )

            expires = 3600
            try:
                part = token.split(".")[1]
                part += "=" * (-len(part) % 4)
                claims = json.loads(
                    base64.urlsafe_b64decode(part.encode())
                )
                if claims.get("exp"):
                    expires = max(
                        60,
                        int(claims["exp"]) - int(time.time()),
                    )
            except Exception:
                # Use the documented one-hour lifetime if token claims
                # cannot be decoded.
                pass

            self.__class__._token = str(token)
            self.__class__._token_expires_at = time.time() + expires
            return self.__class__._token

    async def request(
        self,
        method: str,
        path: str,
        payload: Any = None,
        params: dict | None = None,
    ) -> Any:
        token_refreshed = False
        rate_limit_retries = 0

        while True:
            token = await self._get_token(force=False)
            headers = {"Authorization": f"Bearer {token}"}
            if payload is not None:
                headers["Content-Type"] = "application/json"

            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.request(
                        method,
                        f"{self.base_url}/{path.lstrip('/')}",
                        json=payload,
                        params=params,
                        headers=headers,
                    )

                if response.status_code == 401 and not token_refreshed:
                    token_refreshed = True
                    await self._get_token(force=True)
                    continue

                if response.status_code == 429:
                    if rate_limit_retries >= 3:
                        raise HTTPException(
                            status_code=502,
                            detail=(
                                "5Post API: превышен лимит запросов (429) "
                                "после 3 повторов"
                            ),
                        )

                    retry_after = response.headers.get("Retry-After")
                    try:
                        delay = (
                            float(retry_after)
                            if retry_after
                            else 2 ** rate_limit_retries
                        )
                    except (TypeError, ValueError):
                        delay = 2 ** rate_limit_retries

                    rate_limit_retries += 1
                    await asyncio.sleep(min(max(delay, 1), 30))
                    continue

                response.raise_for_status()

                content_type = response.headers.get("content-type", "")
                if "application/json" in content_type:
                    return response.json()

                return {
                    "content_type": content_type,
                    "content_base64": base64.b64encode(
                        response.content
                    ).decode("ascii"),
                }

            except httpx.HTTPStatusError as exc:
                body = exc.response.text[:2000]
                api_key = settings.fivepost_api_key
                if api_key:
                    body = body.replace(api_key, "[REDACTED]")
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"5Post API {exc.response.status_code}: {body}"
                    ),
                ) from exc
            except httpx.HTTPError as exc:
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"Сетевая ошибка 5Post API: "
                        f"{type(exc).__name__}"
                    ),
                ) from exc

    async def pickup_points(
        self,
        page_number: int = 0,
        page_size: int = 500,
    ) -> Any:
        """Fetch one page of pickup points with per-process throttling."""
        async with self._pickup_lock:
            now = time.monotonic()
            elapsed = now - self.__class__._last_pickup_request_at
            wait_for = self._pickup_request_interval - elapsed
            if wait_for > 0:
                await asyncio.sleep(wait_for)

            # Update before the request so failed calls are throttled too.
            self.__class__._last_pickup_request_at = time.monotonic()

            safe_page_size = min(max(int(page_size), 1), 500)
            return await self.request(
                "POST",
                "/api/v1/pickuppoints/query",
                {
                    "pageNumber": max(int(page_number), 0),
                    "pageSize": safe_page_size,
                },
            )

    async def create_orders(self, payload: dict) -> Any:
        return await self.request("POST", "/api/v3/orders", payload)

    async def create_warehouse(self, payload: list[dict] | dict) -> Any:
        return await self.request("POST", "/api/v1/warehouse", payload)

    async def get_all_warehouses(self, page: int = 0) -> Any:
        if page < 0:
            raise HTTPException(status_code=422, detail="Номер страницы складов 5Post не может быть отрицательным")
        return await self.request("GET", f"/api/v1/getWarehouseAll?page={page}")

    async def get_warehouse(self, warehouse_id: str) -> Any:
        return await self.request("GET", f"/api/v1/warehouse/{quote(str(warehouse_id), safe='')}")

    async def update_warehouse(self, warehouse_id: str, payload: dict) -> Any:
        return await self.request("PUT", f"/api/v1/warehouse/{quote(str(warehouse_id), safe='')}", payload)

    async def create_partner_supply(self, payload: dict, supply_type: str = "dropoff") -> Any:
        if supply_type not in {"dropoff", "courier"}:
            raise HTTPException(status_code=422, detail="Тип поставки 5Post должен быть dropoff или courier")
        return await self.request("POST", f"/api/v1/partnerSupply/{supply_type}", payload)

    async def partner_supply_info(self, supply_id: str) -> Any:
        return await self.request("GET", f"/api/v1/partnerSupply/{quote(supply_id, safe='')}")

    async def order_status(self, payload: list[dict]) -> Any:
        return await self.request("POST", "/api/v1/getOrderStatus", payload)

    async def cancel_by_sender_id(self, sender_order_id: str) -> Any:
        return await self.request(
            "DELETE",
            f"/api/v2/cancelOrder/bySenderOrderId/"
            f"{quote(sender_order_id, safe='')}",
        )

    async def labels_by_sender_id(
        self,
        sender_order_ids: list[str],
        fmt: str = "PDF",
    ) -> Any:
        return await self.request(
            "POST",
            "/api/v1/orderLabels/bySenderOrderId",
            {"senderOrderIds": sender_order_ids},
            {"format": fmt},
        )
