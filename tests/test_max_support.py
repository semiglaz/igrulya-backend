import asyncio
import os
from uuid import uuid4

import httpx
import pytest


def test_parse_private_updates():
    from app.services.max_support import allowed_operators, parse_update

    def msg(kind="dialog", bot=False):
        return {
            "update_type": "message_created",
            "message": {"sender": {"user_id": 42, "is_bot": bot}, "recipient": {"chat_type": kind},
                        "body": {"mid": "m1", "text": " Доставка? "}},
        }
    assert parse_update(msg()).text == "Доставка?"
    assert parse_update(msg("chat")) is None
    assert parse_update(msg(bot=True)) is None
    assert parse_update({"update_type": "bot_started", "timestamp": 10, "user": {"user_id": 42}}).text == "/start"
    assert allowed_operators("34, 45\n34") == {34, 45}
    assert not allowed_operators("34, abc")
    assert not allowed_operators("9223372036854775808")


@pytest.mark.asyncio
async def test_max_to_crm_and_operator_roundtrip(monkeypatch):
    # This test intentionally writes rows. Only the supplied disposable test DB is accepted.
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable migrated PostgreSQL database")
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("JWT_SECRET_KEY", "local-test-key-not-used-in-production")
    from sqlalchemy import select
    from app.main import app
    from app.core.config import settings
    from app.core.security import create_access_token
    from app.db import SessionLocal, engine
    from app.models.entities import User
    from app.models.support import MaxSupportDelivery, SupportTicket
    from app.notifications.max_support_worker import deliver_one
    from app.services.rbac import create_initial_owner

    assert settings.database_url == url, "Refusing to target a different database"
    secret = "local-test-webhook-secret-1234"
    monkeypatch.setattr(settings, "max_support_webhook_secret", secret)
    monkeypatch.setattr(settings, "max_support_bot_token", "local-test-token")
    monkeypatch.setattr(settings, "max_support_operator_ids", "1001,1002")
    customer = 2000 + uuid4().int % 10**12
    delivered = []
    failed_once = False

    def send(request):
        nonlocal failed_once
        assert request.url.host == "platform-api2.max.ru"
        assert request.headers["Authorization"] == "local-test-token"
        body = __import__("json").loads(request.content)["text"]
        uid = int(request.url.params["user_id"])
        if body.startswith("Ваше обращение") and "зарегистрировано" in body and not failed_once:
            failed_once = True
            return httpx.Response(503)
        delivered.append((uid, body))
        return httpx.Response(200, json={"message": {}})

    def update(user_id, text, mid=None):
        return {
            "update_type": "message_created",
            "message": {"sender": {"user_id": user_id, "is_bot": False},
                        "recipient": {"chat_type": "dialog"},
                        "body": {"mid": mid or uuid4().hex, "text": text}},
        }

    try:
        owner_email = f"max-{uuid4().hex}@example.test"
        async with SessionLocal() as db:
            await create_initial_owner(db, owner_email, "random-pass-only-for-local-tests")
            owner_id = await db.scalar(select(User.id).where(User.email == owner_email))
        token, _ = create_access_token(str(owner_id), mfa_authenticated=True)
        auth = {"Authorization": f"Bearer {token}"}
        path = "/api/v1/support/max/webhook"
        crm = "/api/v1/admin/support/tickets"
        headers = {"X-Max-Bot-Api-Secret": secret}

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            original = update(customer, "Где посмотреть статус доставки?")
            assert (await api.post(path, json=original)).status_code == 403
            assert (await api.get(crm)).status_code == 401
            assert (await api.get(crm, headers=auth)).json()["items"] == []
            result = await asyncio.gather(
                api.post(path, headers=headers, json=original),
                api.post(path, headers=headers, json=original),
                api.post(path, headers=headers, json=update(customer, "Уточнение к вопросу")),
            )
            assert [r.status_code for r in result] == [200, 200, 200]
            items = (await api.get(crm, headers=auth)).json()["items"]
            assert len(items) == 1
            ticket = items[0]
            number = ticket["number"]
            assert ticket["status"] == "open"
            assert ticket["first_message"] in ("Где посмотреть статус доставки?", "Уточнение к вопросу")
            assert "max_user_id" not in ticket
            async with SessionLocal() as db:
                pending = (await db.scalars(select(MaxSupportDelivery).where(MaxSupportDelivery.user_id == customer))).all()
                assert len(pending) == 1 and number in pending[0].body

            async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as fake_max:
                # A removed operator cannot receive a pending customer notification or reply.
                monkeypatch.setattr(settings, "max_support_operator_ids", "1001")
                while await deliver_one(fake_max):
                    pass
                assert failed_once
                async with SessionLocal.begin() as db:
                    job = await db.scalar(select(MaxSupportDelivery).where(
                        MaxSupportDelivery.user_id == customer, MaxSupportDelivery.body.is_not(None)))
                    assert job.attempts == 1
                    from datetime import datetime, timezone
                    job.next_attempt_at = datetime.now(timezone.utc)
                while await deliver_one(fake_max):
                    pass
                assert sum(uid == customer and number in body and "зарегистрировано" in body for uid, body in delivered) == 1
                assert not any(uid == 1002 for uid, _ in delivered)

                sent = len(delivered)
                assert (await api.post(path, headers=headers, json=update(1002, f"/reply {number} посторонний текст"))).status_code == 200
                assert not await deliver_one(fake_max)
                assert len(delivered) == sent

                reply = update(1001, f"/reply {number} Ответ поддержки")
                for _ in range(2):
                    assert (await api.post(path, headers=headers, json=reply)).status_code == 200
                while await deliver_one(fake_max):
                    pass
                assert sum(uid == customer and "Ответ поддержки" in body for uid, body in delivered) == 1

                assert (await api.post(path, headers=headers, json=update(1001, f"/close {number}"))).status_code == 200
                assert (await api.get(crm, headers=auth)).json()["items"][0]["status"] == "closed"
                assert (await api.post(path, headers=headers, json=update(customer, "Новый вопрос"))).status_code == 200
                assert len((await api.get(crm, headers=auth)).json()["items"]) == 2

        async with SessionLocal() as db:
            rows = (await db.scalars(select(SupportTicket))).all()
            assert [r.status for r in sorted(rows, key=lambda x: x.id)] == ["closed", "open"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_webhook_rejects_bad_requests_and_dispatches_only_private_messages(monkeypatch):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from app.api import max_support
    from app.core.config import settings
    from app.db import get_db

    class Session:
        @asynccontextmanager
        async def begin(self):
            yield

    async def override_session():
        yield Session()

    app = FastAPI()
    app.include_router(max_support.router)
    app.dependency_overrides[get_db] = override_session
    processor = AsyncMock()
    monkeypatch.setattr(max_support, "process", processor)
    monkeypatch.setattr(settings, "max_support_bot_token", "")
    secret = "local-webhook-secret-for-tests"
    monkeypatch.setattr(settings, "max_support_webhook_secret", secret)
    monkeypatch.setattr(settings, "max_support_operator_ids", "1001,1002")
    path = "/support/max/webhook"
    auth = {"X-Max-Bot-Api-Secret": secret}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        assert (await api.post(path, headers=auth)).status_code == 404
        monkeypatch.setattr(settings, "max_support_bot_token", "local-test-token")
        assert (await api.post(path, content=b"not yet JSON")).status_code == 403
        assert (await api.post(path, headers=auth, content=b"broken JSON")).status_code == 400
        assert (await api.post(path, headers=auth, content=b"a" * (64 * 1024 + 1))).status_code == 413
        message = {"update_type": "message_created",
                   "message": {"sender": {"user_id": 45, "is_bot": False},
                               "recipient": {"chat_type": "chat"},
                               "body": {"mid": "m7", "text": "Вопрос"}}}
        assert (await api.post(path, headers=auth, json=message)).status_code == 200
        processor.assert_not_awaited()
        message["message"]["recipient"]["chat_type"] = "dialog"
        assert (await api.post(path, headers=auth, json=message)).status_code == 200
        processor.assert_awaited_once()
        _, incoming, allowed = processor.await_args.args
        assert (incoming.user_id, incoming.message_id, incoming.text) == (45, "msg:m7", "Вопрос")
        assert allowed == {1001, 1002}
