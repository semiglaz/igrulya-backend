from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
import asyncio

import httpx
from fastapi import HTTPException

from app.core.config import settings


class CDEKClient:
    """Minimal CDEK API v2 client. Credentials must be issued for API integration."""

    def __init__(self) -> None:
        if not settings.cdek_client_id or not settings.cdek_client_secret:
            raise HTTPException(status_code=503, detail="Интеграция СДЭК не настроена: отсутствуют API credentials")
        self.base_url = settings.cdek_api_base_url.rstrip("/")
        self.timeout = settings.cdek_timeout_seconds
        self.client_id = settings.cdek_client_id
        self.client_secret = settings.cdek_client_secret
        self._token: str | None = None
        self._token_expires_at: datetime | None = None
        self._token_lock = asyncio.Lock()

    async def _access_token(self) -> str:
        async with self._token_lock:
            now = datetime.now(timezone.utc)
            if self._token and self._token_expires_at and now < self._token_expires_at - timedelta(seconds=60):
                return self._token

            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    f"{self.base_url}/oauth/token",
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self.client_id,
                        "client_secret": self.client_secret,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            if response.status_code >= 400:
                raise HTTPException(status_code=502, detail="СДЭК отклонил авторизацию API")
            data = response.json()
            token = data.get("access_token")
            expires_in = int(data.get("expires_in", 0))
            if not token or expires_in <= 0:
                raise HTTPException(status_code=502, detail="СДЭК вернул некорректный OAuth-токен")
            self._token = token
            self._token_expires_at = now + timedelta(seconds=expires_in)
            return token

    async def request(self, method: str, path: str, *, json: dict | None = None, params: dict | None = None) -> Any:
        token = await self._access_token()
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.request(
                method,
                f"{self.base_url}{path}",
                json=json,
                params=params,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
        if response.status_code >= 400:
            # Do not expose provider response bodies: they may contain recipient PII.
            raise HTTPException(status_code=502, detail=f"Ошибка API СДЭК (HTTP {response.status_code})")
        if not response.content:
            return {}
        return response.json()

    async def create_order(self, payload: dict) -> dict:
        return await self.request("POST", "/orders", json=payload)

    async def get_order(self, uuid: str) -> dict:
        return await self.request("GET", f"/orders/{uuid}")

    async def get_order_by_number(self, cdek_number: str) -> dict:
        return await self.request("GET", "/orders", params={"cdek_number": cdek_number})

    async def delete_order(self, uuid: str) -> dict:
        return await self.request("DELETE", f"/orders/{uuid}")


def ensure_cdek_request_uuid(payload: dict, existing_payload: dict | None = None) -> dict:
    """Keep the same request UUID across retries after a network timeout."""
    import uuid
    candidate = dict(existing_payload or payload)
    candidate.setdefault("uuid", str(uuid.uuid4()))
    return candidate
