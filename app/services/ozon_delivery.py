import asyncio
import time
import base64
import logging
import hashlib
import re
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from fastapi import HTTPException

from app.core.config import settings

logger = logging.getLogger(__name__)


class OzonDeliveryClient:
    """Client for Ozon Delivery API. Credentials belong in environment variables."""

    _token: str | None = None
    _token_expires_at: float = 0
    _cookies: dict[str, str] = {}
    _lock = asyncio.Lock()

    def __init__(self) -> None:
        if not settings.ozon_client_id or not settings.ozon_client_secret:
            raise HTTPException(status_code=503, detail="Не настроены Ozon Delivery credentials")
        self.base_url = settings.ozon_delivery_api_url.rstrip("/")
        self.auth_url = settings.ozon_oauth_url
        self.timeout = settings.ozon_timeout_seconds

    async def _get_token(self) -> str:
        async with self._lock:
            if self._token and time.time() < self._token_expires_at - 60:
                return self._token
            payload = {
                "client_id": settings.ozon_client_id,
                "client_secret": settings.ozon_client_secret,
                "grant_type": "client_credentials",
                # Match the working Telegram bot integration: request the full
                # Ozon Delivery API scope instead of the narrower legacy website
                # setting, which caused the map token to lack required access.
                "scope": ["delivery-api.all"],
            }
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True,
                                         cookies=self._cookies) as client:
                try:
                    response = await client.post(self.auth_url, json=payload)
                    response.raise_for_status()
                    data = response.json()
                except httpx.HTTPStatusError as exc:
                    # Return provider's diagnostic response, but never echo credentials.
                    body = exc.response.text[:1500]
                    for secret in (settings.ozon_client_secret, settings.ozon_client_id):
                        if secret:
                            body = body.replace(secret, "[REDACTED]")
                    raise HTTPException(
                        status_code=502,
                        detail=f"Ошибка OAuth Ozon Delivery HTTP {exc.response.status_code}: {body}",
                    ) from exc
                except (httpx.HTTPError, ValueError) as exc:
                    raise HTTPException(status_code=502, detail=f"Ошибка соединения OAuth Ozon Delivery: {type(exc).__name__}") from exc
                self.__class__._cookies = dict(client.cookies)
            token = data.get("access_token")
            if not token:
                raise HTTPException(status_code=502, detail="Ozon OAuth не вернул access_token")
            self.__class__._token = str(token)
            expires_in = int(data.get("expires_in", 3600))
            # Ozon Delivery has returned expires_in both as TTL and as an
            # absolute Unix timestamp in different API deployments.
            now = time.time()
            self.__class__._token_expires_at = (
                float(expires_in) if expires_in > now else now + expires_in
            )
            return self.__class__._token

    async def request(self, method: str, path: str, payload: dict | None = None,
                      *, idempotency_key: str | None = None) -> Any:
        token = await self._get_token()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        original_url = f"{self.base_url}/{path.lstrip('/')}"
        base_origin = urlparse(self.base_url)

        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False,
                                     cookies=self._cookies) as client:
            async def send_with_testcookie(access_token: str):
                request_headers = dict(headers)
                request_headers["Authorization"] = f"Bearer {access_token}"
                target_url = original_url
                for _ in range(4):
                    response = await client.request(
                        method, target_url, json=payload, headers=request_headers
                    )
                    if response.status_code not in (302, 307):
                        return response
                    location = response.headers.get("location")
                    if not location:
                        return response
                    redirected = urlparse(urljoin(str(response.url), location))
                    def effective_port(parsed):
                        return parsed.port or (443 if parsed.scheme == "https" else 80)
                    if (redirected.scheme, redirected.hostname, effective_port(redirected)) != (
                        base_origin.scheme, base_origin.hostname, effective_port(base_origin)
                    ):
                        raise HTTPException(status_code=502, detail="Ozon Delivery вернул небезопасный redirect")
                    # Ozon testcookie requires replaying the same HTTP method and JSON
                    # body after the cookie has been set; HTTPX's generic 302 handling
                    # may change POST to GET.
                    # Replay the original endpoint (the redirect is only the
                    # testcookie handshake), preserving method and body.
                    target_url = original_url
                raise HTTPException(status_code=502, detail="Ozon Delivery: превышено число testcookie-переходов")

            try:
                response = await send_with_testcookie(token)
                self.__class__._cookies = dict(client.cookies)
                if response.status_code == 401:
                    self.__class__._token = None
                    self.__class__._token_expires_at = 0
                    token = await self._get_token()
                    response = await send_with_testcookie(token)
                    self.__class__._cookies = dict(client.cookies)
                if path in {"/v1/order/checkout", "/v1/order/create"}:
                    key_fingerprint = hashlib.sha256(idempotency_key.encode()).hexdigest()[:12] if idempotency_key else "none"
                    logger.info("OZON_HTTP_RESPONSE method=%s path=%s status=%s idempotency_fingerprint=%s",
                                method, path, response.status_code, key_fingerprint)
                response.raise_for_status()
                if "application/json" in response.headers.get("content-type", ""):
                    return response.json()
                return {"content_type": response.headers.get("content-type"),
                        "content_base64": base64.b64encode(response.content).decode("ascii")}
            except httpx.HTTPStatusError as exc:
                detail = exc.response.text[:2000]
                if path in {"/v1/order/checkout", "/v1/order/create"}:
                    safe_detail = re.sub(r"(?<!\d)\+?\d[\d ()-]{8,}\d(?!\d)", "[REDACTED_PHONE]", detail)
                    key_fingerprint = hashlib.sha256(idempotency_key.encode()).hexdigest()[:12] if idempotency_key else "none"
                    logger.error("OZON_HTTP_ERROR method=%s path=%s status=%s idempotency_fingerprint=%s response=%s",
                                 method, path, exc.response.status_code, key_fingerprint, safe_detail[:1200])
                raise HTTPException(status_code=502, detail=f"Ozon Delivery API {exc.response.status_code}: {detail}") from exc
            except httpx.HTTPError as exc:
                raise HTTPException(status_code=502, detail=f"Сетевая ошибка Ozon Delivery API: {type(exc).__name__}") from exc

    async def check_client(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/delivery/check-client", payload)

    async def delivery_location(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/delivery/location", payload)

    async def list_delivery_points(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/delivery-point/list", payload)

    async def delivery_point_info(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/delivery-point/info", payload)

    async def check_delivery_points(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/delivery-point/check-availability", payload)

    async def shipment_method_search(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/shipment-method/search", payload)

    async def shipment_method_info(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/shipment-method/info", payload)

    async def checkout(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/order/checkout", payload)

    async def create_order(self, payload: dict, idempotency_key: str) -> Any:
        return await self.request("POST", "/v1/order/create", payload, idempotency_key=idempotency_key)

    async def approve_posting(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/posting/approve", payload)

    async def posting_info(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/posting/info", payload)

    async def posting_search(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/posting/search", payload)

    async def posting_history(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/posting/status-history", payload)

    async def posting_label(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/posting/label", payload)

    async def cancel_posting(self, payload: dict) -> Any:
        return await self.request("POST", "/v1/posting/cancel", payload)
