import io
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.testclient import TestClient
from fastapi.security import HTTPAuthorizationCredentials
from starlette.datastructures import Headers, UploadFile
from starlette.requests import Request
from starlette.responses import Response
from sqlalchemy.dialects.postgresql import dialect as postgresql_dialect

from app.api import auth
from app.api import payments
from app.api import customer
from app import main as main_module
from app.api.auth import router
from app.api.deps import get_current_user
from app.api.admin_deps import get_current_staff
from app.schemas.auth import EmailRequest, LoginRequest, PasswordResetRequest, StaffMfaConfirmRequest
from app.core.security import (
    access_token_matches_version,
    create_access_token,
    decode_access_token,
)
from app.core.config import settings
from app.core.request_size_limit import RequestBodySizeLimitMiddleware
from app.core.security_headers import SecurityHeadersMiddleware
from app.notifications.worker import (
    TelegramBotTokenLogFilter,
    telegram_error_category,
    telegram_error_retryable,
)
from app.db import get_db
from app.models.entities import OrderStatus, PaymentStatus, StaffMfaRecoveryCode
from app.services.order_status_policy import (
    AUTO_EXPIRY_CANCELLATION_COMMENT,
    is_manually_cancelled,
)
from app.services.review_media import (
    MAX_BYTES_PER_USER_PER_24H,
    MAX_FILES_PER_USER_PER_24H,
    review_media_quota_allows,
    delete_expired_unclaimed_review_media,
)
from app.services import rate_limiter
from app.services import mfa


def _http_scope(headers=()):
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/upload",
        "raw_path": b"/upload",
        "query_string": b"",
        "headers": list(headers),
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }


@pytest.mark.asyncio
async def test_request_body_limit_rejects_oversized_content_length_before_app():
    app_called = False
    sent = []

    async def app(_scope, _receive, _send):
        nonlocal app_called
        app_called = True

    async def receive():
        raise AssertionError("oversized declared body must not be read")

    async def send(message):
        sent.append(message)

    middleware = RequestBodySizeLimitMiddleware(app, max_body_size=5)
    await middleware(
        _http_scope([(b"content-length", b"6")]), receive, send
    )

    assert not app_called
    assert sent[0]["status"] == 413
    assert sent[1]["body"] == b'{"detail":"Request body too large"}'


@pytest.mark.asyncio
async def test_request_body_limit_counts_chunked_body_and_allows_in_limit_body():
    async def run_with_body(chunks):
        chunk_iter = iter(chunks)
        sent = []

        async def receive():
            return next(
                chunk_iter,
                {"type": "http.disconnect"},
            )

        async def app(_scope, app_receive, app_send):
            while True:
                message = await app_receive()
                if message["type"] == "http.disconnect":
                    break
                if not message.get("more_body", False):
                    break
            await app_send({"type": "http.response.start", "status": 204, "headers": []})
            await app_send({"type": "http.response.body", "body": b""})

        async def send(message):
            sent.append(message)

        middleware = RequestBodySizeLimitMiddleware(app, max_body_size=5)
        await middleware(_http_scope(), receive, send)
        return sent

    oversized = await run_with_body([
        {"type": "http.request", "body": b"abc", "more_body": True},
        {"type": "http.request", "body": b"def", "more_body": False},
    ])
    within_limit = await run_with_body([
        {"type": "http.request", "body": b"abcde", "more_body": False},
    ])

    assert oversized[0]["status"] == 413
    assert within_limit[0]["status"] == 204


@pytest.mark.asyncio
async def test_security_headers_are_added_without_overriding_existing_values():
    sent = []

    async def app(_scope, _receive, send):
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"x-content-type-options", b"custom")],
        })

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    middleware = SecurityHeadersMiddleware(app)
    await middleware(_http_scope(), receive, send)
    headers = dict(sent[0]["headers"])

    assert headers[b"strict-transport-security"] == b"max-age=31536000"
    assert headers[b"x-content-type-options"] == b"custom"
    assert headers[b"x-frame-options"] == b"DENY"
    assert headers[b"referrer-policy"] == b"strict-origin-when-cross-origin"


def test_telegram_httpx_logs_redact_bot_token_and_errors_use_safe_categories():
    fake_token = "123456789:" + ("A" * 50)
    assert any(
        isinstance(item, TelegramBotTokenLogFilter)
        for item in logging.getLogger("httpx").filters
    )
    record = logging.LogRecord(
        "httpx",
        logging.INFO,
        __file__,
        1,
        "HTTP Request: POST %s \"HTTP/1.1 400 Bad Request\"",
        (f"https://api.telegram.org/bot{fake_token}/sendMessage",),
        None,
    )

    assert TelegramBotTokenLogFilter().filter(record)
    safe_message = record.getMessage()
    assert fake_token not in safe_message
    assert "https://api.telegram.org/bot[REDACTED]/sendMessage" in safe_message
    assert telegram_error_category(400, "Bad Request: chat not found") == "chat_not_found"
    assert telegram_error_category(400, "Bad Request: can't parse entities") == "invalid_message_format"
    assert telegram_error_category(400, f"Bad Request: {fake_token}") == "bad_request"
    assert not telegram_error_retryable(400)
    assert telegram_error_retryable(429)
    assert telegram_error_retryable(503)


@pytest.mark.asyncio
async def test_media_route_rejects_noncanonical_paths_before_review_lookup(monkeypatch, tmp_path):
    private_file = tmp_path / "reviews" / "user-1" / "private.jpg"
    private_file.parent.mkdir(parents=True)
    private_file.write_bytes(b"private review image")
    monkeypatch.setattr(settings, "media_storage_path", str(tmp_path))

    class _UnexpectedSession:
        def __init__(self):
            raise AssertionError("noncanonical media keys must be rejected before DB access")

    monkeypatch.setattr(main_module, "SessionLocal", _UnexpectedSession)

    for key in ("./reviews/user-1/private.jpg", "products/../reviews/user-1/private.jpg"):
        with pytest.raises(HTTPException) as error:
            await main_module.get_media(key)
        assert error.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("moderation_status", "expected_cache_control"),
    [("pending", "private, no-store"), ("published", "public, max-age=86400")],
)
async def test_review_media_cache_policy_tracks_publication_status(
    monkeypatch, tmp_path, moderation_status, expected_cache_control
):
    key = "reviews/user-1/photo.jpg"
    media_file = tmp_path / key
    media_file.parent.mkdir(parents=True)
    media_file.write_bytes(b"review image")
    review = type("TestReview", (), {
        "moderation_status": moderation_status,
        "media": [{"url": f"https://api.example.test/media/{key}"}],
    })()

    class _Rows:
        def scalars(self):
            return self

        def all(self):
            return [review]

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def execute(self, _statement):
            return _Rows()

    monkeypatch.setattr(settings, "media_storage_path", str(tmp_path))
    monkeypatch.setattr(main_module, "SessionLocal", _Session)
    expires = int(main_module.time.time()) + 60
    signature = main_module.hmac.new(
        settings.jwt_secret_key.encode("utf-8"),
        f"{key}:{expires}".encode("utf-8"),
        main_module.hashlib.sha256,
    ).hexdigest()

    response = await main_module.get_media(key, expires=expires, sig=signature)

    assert response.headers["cache-control"] == expected_cache_control


def test_access_token_is_invalidated_by_password_change():
    token, _ = create_access_token("user-1", token_version=1)
    claims = decode_access_token(token)

    assert claims["ver"] == 1
    assert access_token_matches_version(claims["ver"], current_version=1)
    assert not access_token_matches_version(claims["ver"], current_version=2)
    assert access_token_matches_version(None, current_version=1)
    assert not access_token_matches_version(None, current_version=2)


def test_totp_matches_rfc6238_vector_and_rejects_malformed_codes():
    # RFC 6238 SHA-1 test secret; at Unix time 59 the six-digit value is 287082.
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert mfa.matching_totp_step(secret, "287082", now=59) == 1
    assert mfa.matching_totp_step(secret, "28708", now=59) is None
    assert mfa.matching_totp_step(secret, "28708x", now=59) is None


def test_totp_secrets_are_authenticated_encryption_and_recovery_codes_are_hashed(monkeypatch):
    monkeypatch.setattr(settings, "jwt_secret_key", "test-mfa-encryption-secret-long-enough")
    secret = mfa.generate_totp_secret()
    encrypted = mfa.encrypt_totp_secret(secret)
    assert secret not in encrypted
    assert mfa.decrypt_totp_secret(encrypted) == secret

    encoded = bytearray(encrypted.encode("ascii"))
    encoded[-3] = ord("A") if encoded[-3] != ord("A") else ord("B")
    with pytest.raises(Exception):
        mfa.decrypt_totp_secret(encoded.decode("ascii"))

    codes = mfa.generate_recovery_codes()
    assert len(codes) == 10
    assert len(set(codes)) == 10
    staff_id = uuid4()
    assert mfa.recovery_code_digest(staff_id, codes[0]) == mfa.recovery_code_digest(
        staff_id, codes[0].lower()
    )
    assert mfa.recovery_code_digest(staff_id, codes[0]) != mfa.recovery_code_digest(
        uuid4(), codes[0]
    )


@pytest.mark.asyncio
async def test_staff_mfa_verification_consumes_recovery_code_once(monkeypatch):
    code = "A1B2-C3D4-E5F6-0718-90AB"
    staff_id = uuid4()
    recovery = type("Recovery", (), {"used_at": None})()
    staff = type("Staff", (), {
        "id": staff_id,
        "two_factor_secret_encrypted": "encrypted",
        "two_factor_last_used_step": None,
    })()
    results = iter((recovery, None))

    class _Session:
        async def scalar(self, _statement):
            return next(results)

    monkeypatch.setattr(auth, "decrypt_totp_secret", lambda _value: "test-secret")
    monkeypatch.setattr(auth, "matching_totp_step", lambda *_args, **_kwargs: None)
    assert await auth._verify_staff_mfa(_Session(), staff, code)
    assert recovery.used_at is not None
    assert not await auth._verify_staff_mfa(_Session(), staff, code)


class _LoginResult:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _LoginSession:
    def __init__(self, user, staff, role_id):
        self.user, self.staff, self.role_id = user, staff, role_id
        self.scalar_results = iter((staff, role_id))
        self.added = []
        self.commits = 0

    async def execute(self, _statement):
        return _LoginResult(self.user)

    async def scalar(self, _statement):
        return next(self.scalar_results)

    def add(self, value):
        self.added.append(value)

    async def flush(self):
        pass

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_privileged_login_requires_mfa_and_marks_access_and_refresh_sessions(monkeypatch):
    user_id, staff_id = uuid4(), uuid4()
    user = type("TestUser", (), {
        "id": user_id, "is_active": True, "password_hash": "password-hash",
        "email": "owner@example.com", "is_email_verified": True, "auth_token_version": 1,
    })()
    staff = type("TestStaff", (), {
        "id": staff_id, "two_factor_enabled": True,
        "two_factor_secret_encrypted": "encrypted", "two_factor_last_used_step": 55,
    })()
    session = _LoginSession(user, staff, role_id=uuid4())

    async def no_op_limit(*_args, **_kwargs):
        pass

    monkeypatch.setattr(auth, "enforce_rate_limit", no_op_limit)
    monkeypatch.setattr(auth, "_check_browser_origin", lambda _request: None)
    monkeypatch.setattr(auth, "verify_password", lambda *_args: True)
    monkeypatch.setattr(auth, "decrypt_totp_secret", lambda _value: "test-secret")
    monkeypatch.setattr(auth, "matching_totp_step", lambda *_args, **_kwargs: 56)
    result = await auth.login(
        LoginRequest(identifier="owner@example.com", password="correct-password", totp_code="123456"),
        _http_request(), Response(), session,
    )
    claims = decode_access_token(result.access_token)
    refresh_rows = [item for item in session.added if getattr(item, "token_hash", None)]
    assert claims["mfa"] is True
    assert staff.two_factor_last_used_step == 56
    assert len(refresh_rows) == 1
    assert refresh_rows[0].mfa_verified is True


@pytest.mark.asyncio
async def test_privileged_login_without_totp_code_is_rejected(monkeypatch):
    user = type("TestUser", (), {
        "id": uuid4(), "is_active": True, "password_hash": "password-hash",
        "email": "admin@example.com", "is_email_verified": True, "auth_token_version": 1,
    })()
    staff = type("TestStaff", (), {
        "id": uuid4(), "two_factor_enabled": True, "two_factor_secret_encrypted": "encrypted",
        "two_factor_last_used_step": None,
    })()
    session = _LoginSession(user, staff, role_id=uuid4())

    async def no_op_limit(*_args, **_kwargs):
        pass

    monkeypatch.setattr(auth, "enforce_rate_limit", no_op_limit)
    monkeypatch.setattr(auth, "_check_browser_origin", lambda _request: None)
    monkeypatch.setattr(auth, "verify_password", lambda *_args: True)
    with pytest.raises(HTTPException) as error:
        await auth.login(
            LoginRequest(identifier="admin@example.com", password="correct-password"),
            _http_request(), Response(), session,
        )
    assert error.value.status_code == 428
    assert session.added == []


@pytest.mark.asyncio
async def test_admin_dependency_rejects_privileged_staff_without_mfa_claim():
    staff = type("Staff", (), {"id": uuid4()})()
    user = type("User", (), {"id": uuid4(), "_mfa_authenticated": False})()

    class _Session:
        async def execute(self, _statement):
            return _LoginResult(staff)

        async def scalar(self, _statement):
            return uuid4()

    with pytest.raises(HTTPException) as error:
        await get_current_staff(user, _Session())
    assert error.value.status_code == 403
    assert "MFA" in error.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("mfa_verified", [False, True])
async def test_privileged_refresh_preserves_mfa_assurance_and_rejects_legacy_session(
    monkeypatch, mfa_verified
):
    user_id = uuid4()
    session_row = type("Refresh", (), {
        "user_id": user_id, "revoked_at": None,
        "expires_at": datetime.now(timezone.utc) + timedelta(days=1),
        "mfa_verified": mfa_verified, "replaced_by_id": None,
    })()
    user = type("User", (), {
        "id": user_id, "is_active": True, "email": "owner@example.com",
        "is_email_verified": True, "auth_token_version": 1,
    })()
    staff = type("Staff", (), {
        "id": uuid4(), "two_factor_enabled": True, "is_active": True,
    })()

    class _Session:
        def __init__(self):
            self.scalar_results = iter((session_row, user, staff, uuid4()))
            self.added = []
            self.commits = 0

        async def scalar(self, _statement):
            return next(self.scalar_results)

        def add(self, value):
            self.added.append(value)

        async def flush(self):
            pass

        async def commit(self):
            self.commits += 1

    monkeypatch.setattr(auth, "_check_browser_origin", lambda _request: None)
    request = _http_request(headers=(("cookie", f"{auth.REFRESH_COOKIE_NAME}=refresh-secret"),))
    response = Response()
    session = _Session()
    if not mfa_verified:
        with pytest.raises(HTTPException) as error:
            await auth.refresh_access_token(request, response, session)
        assert error.value.status_code == 401
        assert session_row.revoked_at is not None
        assert session.added == []
        return

    result = await auth.refresh_access_token(request, response, session)
    assert decode_access_token(result.access_token)["mfa"] is True
    rotated = [item for item in session.added if getattr(item, "token_hash", None)]
    assert len(rotated) == 1
    assert rotated[0].mfa_verified is True


@pytest.mark.asyncio
async def test_staff_mfa_setup_enables_account_and_returns_one_time_recovery_codes(monkeypatch):
    user_id, staff_id, role_id = uuid4(), uuid4(), uuid4()
    user = type("TestUser", (), {
        "id": user_id, "is_active": True, "password_hash": "password-hash",
        "email": "owner@example.com", "phone": None, "auth_token_version": 1,
    })()
    staff = type("TestStaff", (), {
        "id": staff_id, "two_factor_enabled": False,
        "two_factor_pending_secret_encrypted": "pending-secret",
        "two_factor_secret_encrypted": None, "two_factor_last_used_step": None,
    })()

    class _SetupSession:
        def __init__(self):
            self.scalar_results = iter((user, staff, role_id))
            self.added = []
            self.commits = 0

        async def scalar(self, _statement):
            return next(self.scalar_results)

        def add(self, value):
            self.added.append(value)

        async def flush(self):
            pass

        async def commit(self):
            self.commits += 1

    async def no_op_limit(*_args, **_kwargs):
        pass

    monkeypatch.setattr(auth, "enforce_rate_limit", no_op_limit)
    monkeypatch.setattr(auth, "_check_browser_origin", lambda _request: None)
    monkeypatch.setattr(auth, "verify_password", lambda *_args: True)
    monkeypatch.setattr(auth, "decrypt_totp_secret", lambda _value: "test-secret")
    monkeypatch.setattr(auth, "matching_totp_step", lambda *_args, **_kwargs: 77)
    monkeypatch.setattr(auth, "generate_recovery_codes", lambda: [f"{i:020X}" for i in range(10)])
    session = _SetupSession()
    result = await auth.confirm_staff_mfa_setup(
        StaffMfaConfirmRequest(
            identifier="owner@example.com", password="correct-password", code="123456"
        ),
        _http_request(), Response(), session,
    )
    claims = decode_access_token(result.access_token)
    recovery_rows = [item for item in session.added if isinstance(item, StaffMfaRecoveryCode)]
    assert staff.two_factor_enabled is True
    assert staff.two_factor_secret_encrypted == "pending-secret"
    assert staff.two_factor_pending_secret_encrypted is None
    assert staff.two_factor_last_used_step == 77
    assert len(result.recovery_codes) == 10
    assert len(recovery_rows) == 10
    assert claims["mfa"] is True
    assert session.commits == 1


def _http_request(*, client=("127.0.0.1", 12345), headers=()):
    encoded_headers = [(name.lower().encode(), value.encode()) for name, value in headers]
    return Request({
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": "/", "raw_path": b"/", "query_string": b"", "headers": encoded_headers,
        "client": client, "server": ("test", 80),
    })


def test_rate_limit_keys_are_secret_hmacs(monkeypatch):
    monkeypatch.setattr(settings, "jwt_secret_key", "first-test-secret")
    first = rate_limiter.rate_limit_key_hash("login", "account", "buyer@example.com")
    assert len(first) == 64
    assert "buyer" not in first
    monkeypatch.setattr(settings, "jwt_secret_key", "rotated-test-secret")
    assert rate_limiter.rate_limit_key_hash("login", "account", "buyer@example.com") != first


def test_trusted_client_ip_ignores_untrusted_forwarded_headers(monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxy_ips", "192.0.2.0/24")
    request = _http_request(
        client=("192.0.2.12", 8080),
        headers=(("x-forwarded-for", "198.51.100.8, 192.0.2.7"),),
    )
    assert rate_limiter.trusted_client_ip(request) == "198.51.100.8"

    direct_request = _http_request(
        client=("198.51.100.9", 8080),
        headers=(("x-forwarded-for", "203.0.113.20"),),
    )
    assert rate_limiter.trusted_client_ip(direct_request) is None

    malformed_request = _http_request(
        client=("192.0.2.12", 8080),
        headers=(("x-forwarded-for", "attacker-controlled"),),
    )
    assert rate_limiter.trusted_client_ip(malformed_request) == "192.0.2.12"


@pytest.mark.asyncio
async def test_rate_limit_uses_atomic_postgres_upsert_and_returns_retry_after(monkeypatch):
    monkeypatch.setattr(settings, "trusted_proxy_ips", "")
    now = datetime.now(timezone.utc)

    class _Result:
        def one(self):
            return (3, now)

    class _Session:
        def __init__(self):
            self.statement = None
            self.commits = 0

        async def execute(self, statement):
            self.statement = statement
            return _Result()

        async def commit(self):
            self.commits += 1

    session = _Session()
    with pytest.raises(HTTPException) as error:
        await rate_limiter.enforce_rate_limit(
            session, _http_request(), action="auth_login", account="buyer@example.com",
            account_limit=2, account_period=timedelta(minutes=1),
        )

    sql = str(session.statement.compile(dialect=postgresql_dialect()))
    assert "ON CONFLICT" in sql
    assert "DO UPDATE" in sql
    assert session.commits == 1
    assert error.value.status_code == 429
    assert 1 <= int(error.value.headers["Retry-After"]) <= 60


@pytest.mark.asyncio
async def test_auth_login_forgot_and_resend_apply_limits(monkeypatch):
    calls = []

    async def record_limit(_db, _request, **kwargs):
        calls.append(kwargs)

    class _EmptyResult:
        def scalar_one_or_none(self):
            return None

    class _Session:
        async def scalar(self, _statement):
            return None

        async def execute(self, _statement):
            return _EmptyResult()

    monkeypatch.setattr(auth, "enforce_rate_limit", record_limit)
    monkeypatch.setattr(auth, "_check_browser_origin", lambda _request: None)
    session = _Session()
    request = _http_request()
    await auth.resend_verification(EmailRequest(email="buyer@example.com"), request, session)
    await auth.forgot_password(EmailRequest(email="buyer@example.com"), request, session)
    with pytest.raises(HTTPException) as error:
        await auth.login(LoginRequest(identifier="buyer@example.com", password="wrong-password"),
                          request, Response(), session)

    assert error.value.status_code == 401
    assert [call["action"] for call in calls] == ["email_resend", "password_forgot", "auth_login"]
    assert all(call["account_limit"] for call in calls)
    assert all(call["ip_limit"] for call in calls)


@pytest.mark.asyncio
async def test_auth_dependency_rejects_access_token_from_previous_password_version():
    user_id = uuid4()
    current_user = type("TestUser", (), {
        "id": user_id,
        "is_active": True,
        "auth_token_version": 2,
    })()

    class _UserSession:
        async def execute(self, _statement):
            return _QueryResult(current_user)

    old_token, _ = create_access_token(str(user_id), token_version=1)
    with pytest.raises(HTTPException) as error:
        await get_current_user(
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=old_token),
            _UserSession(),
        )
    assert error.value.status_code == 401

    current_token, _ = create_access_token(str(user_id), token_version=2)
    resolved_user = await get_current_user(
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=current_token),
        _UserSession(),
    )
    assert resolved_user is current_user


def test_payment_reconciliation_distinguishes_manual_and_expiry_cancellations():
    assert is_manually_cancelled(OrderStatus.CANCELLED, None)
    assert is_manually_cancelled(OrderStatus.CANCELLED, "Cancelled by customer")
    assert not is_manually_cancelled(
        OrderStatus.CANCELLED, AUTO_EXPIRY_CANCELLATION_COMMENT
    )
    assert not is_manually_cancelled(OrderStatus.PAID, None)


def test_review_media_upload_quota_enforces_daily_and_review_caps():
    assert review_media_quota_allows(
        files_last_24h=9,
        bytes_last_24h=MAX_BYTES_PER_USER_PER_24H - 1024,
        files_for_order_product=4,
        incoming_bytes=1024,
    )
    assert not review_media_quota_allows(
        files_last_24h=MAX_FILES_PER_USER_PER_24H,
        bytes_last_24h=0,
        files_for_order_product=0,
        incoming_bytes=1,
    )
    assert not review_media_quota_allows(
        files_last_24h=0,
        bytes_last_24h=MAX_BYTES_PER_USER_PER_24H,
        files_for_order_product=0,
        incoming_bytes=1,
    )
    assert not review_media_quota_allows(
        files_last_24h=0,
        bytes_last_24h=0,
        files_for_order_product=5,
        incoming_bytes=1,
    )


@pytest.mark.asyncio
async def test_review_upload_persists_quota_record_and_file(monkeypatch, tmp_path):
    user_id, order_id, product_id = uuid4(), uuid4(), uuid4()
    user = type("TestUser", (), {"id": user_id})()
    order = type("TestOrder", (), {"id": order_id, "status": "completed"})()

    class _Stats:
        def one(self):
            return (0, 0)

    class _Session:
        def __init__(self):
            self.scalar_results = iter((order, uuid4(), order, uuid4(), user_id, None, 0))
            self.added = []
            self.commits = 0
            self.rollbacks = 0

        async def scalar(self, _statement):
            return next(self.scalar_results)

        async def execute(self, _statement):
            return _Stats()

        async def rollback(self):
            self.rollbacks += 1

        def add(self, value):
            self.added.append(value)

        async def commit(self):
            self.commits += 1

    monkeypatch.setattr(settings, "media_storage_path", str(tmp_path))
    session = _Session()
    upload = UploadFile(
        filename="photo.jpg",
        file=io.BytesIO(b"\xff\xd8\xffimage"),
        headers=Headers({"content-type": "image/jpeg"}),
    )

    result = await customer.upload_review_media(
        str(order_id), str(product_id), upload, user, session
    )

    assert result["size_bytes"] == len(b"\xff\xd8\xffimage")
    assert len(session.added) == 1
    assert session.added[0].object_key == result["object_key"]
    assert session.added[0].size_bytes == result["size_bytes"]
    assert session.commits == 1
    assert session.rollbacks == 1
    assert (tmp_path / result["object_key"]).is_file()


@pytest.mark.asyncio
async def test_review_upload_rejects_exceeded_daily_quota(monkeypatch, tmp_path):
    user_id, order_id, product_id = uuid4(), uuid4(), uuid4()
    user = type("TestUser", (), {"id": user_id})()
    order = type("TestOrder", (), {"id": order_id, "status": "completed"})()

    class _Stats:
        def one(self):
            return (MAX_FILES_PER_USER_PER_24H, 0)

    class _Session:
        def __init__(self):
            self.scalar_results = iter((order, uuid4(), order, uuid4(), user_id, None, 0))

        async def scalar(self, _statement):
            return next(self.scalar_results)

        async def execute(self, _statement):
            return _Stats()

        async def rollback(self):
            pass

    monkeypatch.setattr(settings, "media_storage_path", str(tmp_path))
    upload = UploadFile(
        filename="photo.jpg",
        file=io.BytesIO(b"\xff\xd8\xffimage"),
        headers=Headers({"content-type": "image/jpeg"}),
    )
    with pytest.raises(HTTPException) as error:
        await customer.upload_review_media(
            str(order_id), str(product_id), upload, user, _Session()
        )
    assert error.value.status_code == 429
    assert list(tmp_path.rglob("*")) == []


@pytest.mark.asyncio
async def test_expired_unclaimed_review_media_is_removed_from_disk_and_ledger(tmp_path):
    key = "reviews/user-1/expired.jpg"
    media_file = tmp_path / key
    media_file.parent.mkdir(parents=True)
    media_file.write_bytes(b"orphaned review media")
    row = type("TestUpload", (), {"object_key": key})()

    class _Rows:
        def scalars(self):
            return self

        def all(self):
            return [row]

    class _Session:
        def __init__(self):
            self.deleted = []
            self.commits = 0

        async def execute(self, statement):
            sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
            assert "review_media_uploads.review_id IS NULL" in sql
            assert "review_media_uploads.created_at <" in sql
            return _Rows()

        async def delete(self, value):
            self.deleted.append(value)

        async def commit(self):
            self.commits += 1

    session = _Session()
    removed = await delete_expired_unclaimed_review_media(
        session,
        str(tmp_path),
        now=datetime.now(timezone.utc),
    )

    assert removed == 1
    assert session.deleted == [row]
    assert session.commits == 1
    assert not media_file.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("history_comment", "expected_order_status", "expects_refund"),
    [
        ("Cancelled by customer", OrderStatus.CANCELLED, True),
        (AUTO_EXPIRY_CANCELLATION_COMMENT, OrderStatus.WAITING_RESTOCK, False),
    ],
)
async def test_return_status_keeps_manual_cancellation_and_refunds_late_payment(
    monkeypatch, history_comment, expected_order_status, expects_refund
):
    order_id = uuid4()
    payment_id = uuid4()
    order = type("TestOrder", (), {
        "id": order_id,
        "order_number": "TEST-1",
        "status": OrderStatus.CANCELLED,
        "payment_status": PaymentStatus.PENDING,
    })()
    payment = type("TestPayment", (), {
        "id": payment_id,
        "order_id": order_id,
        "provider_payment_id": "provider-payment-1",
        "amount": Decimal("100.00"),
        "currency": "RUB",
        "provider": "yookassa",
        "status": PaymentStatus.PENDING,
        "raw_response": None,
        "provider_status_cache": None,
        "provider_checked_at": None,
    })()
    history = type("TestHistory", (), {"comment": history_comment})()

    class _EmptyScalarRows:
        def all(self):
            return []

    class _EmptyRows:
        def scalars(self):
            return _EmptyScalarRows()

    class _Session:
        def __init__(self):
            self.rollback_count = 0
            self.added = []
            self.commits = 0
            self.scalar_results = iter((order, payment, payment, order, payment_id, None, history, None))

        async def scalar(self, _statement):
            return next(self.scalar_results)

        async def rollback(self):
            self.rollback_count += 1

        async def execute(self, _statement):
            return _EmptyRows()

        def add(self, value):
            self.added.append(value)

        async def commit(self):
            self.commits += 1

    session = _Session()
    refund_calls = []

    class _YooKassa:
        async def get_payment(self, _provider_payment_id):
            assert session.rollback_count == 1
            return {
                "status": "succeeded",
                "amount": {"value": "100.00", "currency": "RUB"},
            }

    async def record_refund(*_args, **_kwargs):
        refund_calls.append(True)

    async def no_op(*_args, **_kwargs):
        pass

    monkeypatch.setattr(payments, "enforce_rate_limit", no_op)
    monkeypatch.setattr(payments, "YooKassaClient", _YooKassa)
    monkeypatch.setattr(payments, "auto_refund_cancelled_order_payment", record_refund)
    monkeypatch.setattr(payments, "enqueue_order_event", no_op)

    result = await payments.get_payment_return_status(
        str(order_id), _http_request(), BackgroundTasks(), session
    )

    assert order.status == expected_order_status
    assert result["order_status"] == expected_order_status.value
    assert result["payment_status"] == PaymentStatus.SUCCEEDED.value
    assert bool(refund_calls) is expects_refund


@pytest.mark.asyncio
async def test_payment_return_reuses_fresh_provider_status_cache(monkeypatch):
    order_id = uuid4()
    payment_id = uuid4()
    order = type("TestOrder", (), {
        "id": order_id,
        "order_number": "TEST-CACHE",
        "status": OrderStatus.AWAITING_PAYMENT,
        "payment_status": PaymentStatus.PENDING,
    })()
    payment = type("TestPayment", (), {
        "id": payment_id,
        "order_id": order_id,
        "provider_payment_id": "provider-payment-cache",
        "amount": Decimal("100.00"),
        "currency": "RUB",
        "provider": "yookassa",
        "status": PaymentStatus.PENDING,
        "raw_response": None,
        "provider_checked_at": datetime.now(timezone.utc),
        "provider_status_cache": {
            "status": "pending",
            "amount": {"value": "100.00", "currency": "RUB"},
        },
    })()

    class _Session:
        def __init__(self):
            self.scalar_results = iter((order, payment, payment, order, payment_id))
            self.commits = 0
            self.rollbacks = 0

        async def scalar(self, _statement):
            return next(self.scalar_results)

        async def commit(self):
            self.commits += 1

        async def rollback(self):
            self.rollbacks += 1

    limit_calls = []

    async def record_limit(_db, _request, **kwargs):
        limit_calls.append(kwargs)

    class _UnexpectedYooKassa:
        async def get_payment(self, _payment_id):
            raise AssertionError("fresh cached status must avoid a provider request")

    monkeypatch.setattr(payments, "enforce_rate_limit", record_limit)
    monkeypatch.setattr(payments, "YooKassaClient", _UnexpectedYooKassa)
    session = _Session()
    result = await payments.get_payment_return_status(
        str(order_id), _http_request(), BackgroundTasks(), session
    )

    assert result["provider_status"] == "pending"
    assert result["paid"] is False
    assert session.rollbacks == 0
    assert session.commits == 1
    assert [call["action"] for call in limit_calls] == [
        "payment_return_ip", "payment_return_order"
    ]
    assert limit_calls[1]["resource"] == str(order_id)
    assert limit_calls[1]["resource_limit"] == 40


@pytest.mark.asyncio
async def test_password_reset_increments_access_token_version(monkeypatch):
    user_id = uuid4()
    token = type("TestActionToken", (), {
        "used_at": None,
        "expires_at": datetime.now(timezone.utc) + timedelta(minutes=5),
        "user_id": user_id,
    })()
    user = type("TestUser", (), {
        "id": user_id,
        "is_active": True,
        "password_hash": "old-hash",
        "auth_token_version": 1,
        "is_email_verified": False,
    })()

    class _EmptyScalarRows:
        def all(self):
            return []

    class _EmptyRows:
        def scalars(self):
            return _EmptyScalarRows()

    class _ResetSession:
        def __init__(self):
            self.scalar_results = iter((token, user))
            self.commits = 0

        async def scalar(self, _statement):
            return next(self.scalar_results)

        async def execute(self, _statement):
            return _EmptyRows()

        async def commit(self):
            self.commits += 1

    monkeypatch.setattr(auth, "_check_browser_origin", lambda _request: None)
    monkeypatch.setattr(auth, "hash_password", lambda _password: "new-hash")
    session = _ResetSession()
    payload = PasswordResetRequest(
        token="a" * 32,
        password="new-valid-password",
        password_confirm="new-valid-password",
    )

    response = await auth.reset_password(payload, object(), Response(), session)

    assert response["reset"] is True
    assert user.password_hash == "new-hash"
    assert user.auth_token_version == 2
    assert session.commits == 1


class _QueryResult:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _FakeSession:
    def __init__(self, existing_user):
        self.existing_user = existing_user
        self.added = []

    async def execute(self, _statement):
        return _QueryResult(self.existing_user)

    def add(self, value):
        self.added.append(value)

    async def flush(self):
        pass

    async def commit(self):
        pass


@pytest.mark.parametrize("existing_user", [None, object()])
def test_registration_response_does_not_disclose_existing_account(monkeypatch, existing_user):
    async def no_op(*_args, **_kwargs):
        pass

    monkeypatch.setattr(auth, "_check_browser_origin", lambda _request: None)
    monkeypatch.setattr(auth, "hash_password", lambda _password: "test-hash")
    monkeypatch.setattr(auth, "attach_referral_on_registration", no_op)
    monkeypatch.setattr(auth, "_send_verification", no_op)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: _FakeSession(existing_user)

    payload = {
        "email": "buyer@example.com",
        "password": "valid-test-password",
        "password_confirm": "valid-test-password",
        "first_name": "Test",
        "last_name": "Buyer",
        "privacy_policy_accepted": True,
    }
    with TestClient(app) as client:
        response = client.post("/auth/register", json=payload)

    assert response.status_code == 201
    assert response.json() == {
        "registered": True,
        "email": "buyer@example.com",
        "verification_required": True,
        "message": "Если регистрацию можно завершить, письмо подтверждения будет отправлено на указанный адрес.",
    }


@pytest.mark.parametrize(
    ("app_env", "api_docs_enabled", "expected_enabled"),
    [
        ("production", "true", False),
        (None, "true", False),
        ("development", "false", False),
        ("development", "true", True),
    ],
)
def test_api_docs_require_explicit_opt_in_and_non_production_environment(
    app_env, api_docs_enabled, expected_enabled
):
    project_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env.update({
        "DEBUG": "false",
        "DATABASE_URL": "postgresql+asyncpg://test:test@localhost/test",
        "JWT_SECRET_KEY": "test-secret-key-for-import-only",
        "API_DOCS_ENABLED": api_docs_enabled,
    })
    if app_env is None:
        env.pop("APP_ENV", None)
    else:
        env["APP_ENV"] = app_env
    script = (
        "from app.main import app; "
        "paths = {getattr(route, 'path', None) for route in app.routes}; "
        f"expected = {expected_enabled!r}; "
        "assert (app.openapi_url is not None) is expected; "
        "assert (app.redoc_url is not None) is expected; "
        "assert bool({'/docs', '/redoc', '/openapi.json'} & paths) is expected"
    )
    subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_dir,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )


def test_full_alembic_offline_upgrade_and_downgrade_generate_sql():
    project_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env.update({
        "APP_ENV": "production",
        "DEBUG": "false",
        "DATABASE_URL": "postgresql+asyncpg://test:test@localhost/test",
        "JWT_SECRET_KEY": "test-secret-key-for-import-only",
    })

    upgrade = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"],
        cwd=project_dir,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "DO $migration$" in upgrade.stdout
    assert "CREATE TABLE rate_limit_windows" in upgrade.stdout
    assert "CREATE TABLE staff_mfa_recovery_codes" in upgrade.stdout
    assert "UPDATE notification_deliveries" in upgrade.stdout
    assert "bot API URL" in upgrade.stdout

    downgrade = subprocess.run(
        [sys.executable, "-m", "alembic", "downgrade", "head:base", "--sql"],
        cwd=project_dir,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "DROP TABLE IF EXISTS refresh_sessions" in downgrade.stdout
    assert "DROP TABLE alembic_version" in downgrade.stdout
