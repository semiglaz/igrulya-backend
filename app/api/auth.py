from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from app.db import get_db
from app.models.entities import User, UserProfile, RefreshSession, StaffAccount, AuditLog, AuthActionToken, UserConsent, UserConsent
from app.services.referrals import attach_referral_on_registration
from app.schemas.auth import RegisterRequest, LoginRequest, TokenResponse, UserResponse, RegisterResponse, EmailRequest, TokenActionRequest, PasswordResetRequest
from app.core.security import (hash_password, verify_password, create_access_token)
from app.api.deps import get_current_user
from app.core.config import settings
from app.services.refresh_tokens import create_refresh_token, hash_refresh_token
from app.services.phone import normalize_phone_number, phone_lookup_variants
from app.services.email import send_email
import hashlib
import secrets

router = APIRouter(prefix="/auth", tags=["auth"])

REFRESH_COOKIE_NAME = "igrulya_refresh"


def _allowed_browser_origins() -> set[str]:
    return {value.strip() for value in settings.cors_allowed_origins.split(",") if value.strip()}


def _check_browser_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and origin not in _allowed_browser_origins():
        raise HTTPException(status_code=403, detail="Недопустимый источник запроса")


def _set_refresh_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=token,
        max_age=settings.refresh_token_expire_days * 24 * 60 * 60,
        httponly=True,
        secure=True,
        samesite="lax",
        path=f"{settings.api_v1_prefix}/auth",
    )


async def _issue_refresh_session(db: AsyncSession, user: User, response: Response) -> None:
    raw_token = create_refresh_token()
    session = RefreshSession(
        user_id=user.id,
        token_hash=hash_refresh_token(raw_token),
        expires_at=datetime.now(timezone.utc) + timedelta(days=settings.refresh_token_expire_days),
    )
    db.add(session)
    await db.flush()
    _set_refresh_cookie(response, raw_token)


def normalize_phone(phone: str | None) -> str | None:
    try:
        return normalize_phone_number(phone)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

def to_user_response(user: User) -> UserResponse:
    return UserResponse(
        id=str(user.id),
        email=user.email,
        phone=user.phone,
        is_email_verified=user.is_email_verified,
        is_phone_verified=user.is_phone_verified,
        is_active=user.is_active,
    )

def _token_digest(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()

async def _issue_action_token(db: AsyncSession, user: User, purpose: str, minutes: int) -> str:
    now = datetime.now(timezone.utc)
    previous = (await db.execute(select(AuthActionToken).where(
        AuthActionToken.user_id == user.id, AuthActionToken.purpose == purpose,
        AuthActionToken.used_at.is_(None)
    ))).scalars().all()
    for row in previous:
        row.used_at = now
    raw = secrets.token_urlsafe(32)
    db.add(AuthActionToken(user_id=user.id, purpose=purpose, token_hash=_token_digest(raw),
                           expires_at=now + timedelta(minutes=minutes)))
    await db.flush()
    return raw

async def _send_verification(db: AsyncSession, user: User) -> None:
    if not user.email:
        return
    raw = await _issue_action_token(db, user, "verify_email", 60 * 24)
    url = f"{settings.store_frontend_url.rstrip('/')}/account/verify?token={raw}"
    await send_email(user.email, "Подтверждение email — ИГРУЛЯ",
                    f"Здравствуйте!\n\nПодтвердите email для аккаунта ИГРУЛЯ по ссылке (действует 24 часа):\n{url}\n\nЕсли вы не регистрировались, проигнорируйте письмо.")

@router.post("/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED)
async def register(payload: RegisterRequest, request: Request, db: AsyncSession = Depends(get_db)):
    _check_browser_origin(request)
    email = str(payload.email).strip().lower() if payload.email else None
    phone = normalize_phone(payload.phone)
    if not email:
        raise HTTPException(status_code=422, detail="Для регистрации требуется email для подтверждения аккаунта")
    conditions = [func.lower(User.email) == email]
    if phone:
        conditions.append(User.phone.in_(phone_lookup_variants(phone)))
    existing = await db.execute(select(User).where(or_(*conditions)))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Пользователь с такими данными уже существует")

    user = User(email=email, phone=phone, password_hash=hash_password(payload.password),
        is_active=True, is_email_verified=False,
        privacy_consent_at=datetime.now(timezone.utc) if payload.privacy_policy_accepted else None,
        pdn_transfer_consent_at=datetime.now(timezone.utc) if payload.pdn_transfer_accepted else None,
        marketing_consent_at=datetime.now(timezone.utc) if payload.marketing_consent_accepted else None,
        consent_policy_version="2026-11")
    db.add(user)
    await db.flush()
    now = datetime.now(timezone.utc)
    db.add(UserConsent(user_id=user.id, consent_type="personal_data", document_version="2026-11", action="granted", details={"policy": True}, source="registration", occurred_at=now))
    if payload.pdn_transfer_accepted:
        db.add(UserConsent(user_id=user.id, consent_type="pdn_transfer", document_version="2026-11", action="granted", details={"legacy_registration_flag": True}, source="registration", occurred_at=now))
    if payload.marketing_consent_accepted:
        db.add(UserConsent(user_id=user.id, consent_type="marketing", document_version="2026-11-30", action="granted", details={"channel": "email"}, source="registration", occurred_at=now))
    db.add(UserProfile(user_id=user.id, first_name=payload.first_name.strip(), last_name=payload.last_name.strip()))
    await attach_referral_on_registration(db, user, payload.referral_code)
    await _send_verification(db, user)
    await db.commit()
    return RegisterResponse(email=email, message="Письмо подтверждения отправлено. Проверьте почту.")

@router.post("/email/verify")
async def verify_email(payload: TokenActionRequest, request: Request, db: AsyncSession = Depends(get_db)):
    _check_browser_origin(request)
    now = datetime.now(timezone.utc)
    token = await db.scalar(select(AuthActionToken).where(
        AuthActionToken.token_hash == _token_digest(payload.token), AuthActionToken.purpose == "verify_email"
    ).with_for_update())
    if token is None or token.used_at is not None or token.expires_at <= now:
        raise HTTPException(status_code=400, detail="Ссылка подтверждения недействительна или истекла")
    user = await db.scalar(select(User).where(User.id == token.user_id).with_for_update())
    if user is None or not user.is_active:
        raise HTTPException(status_code=400, detail="Учётная запись недоступна")
    user.is_email_verified = True
    token.used_at = now
    await db.commit()
    return {"verified": True, "message": "Email подтверждён. Теперь можно войти."}

@router.post("/email/resend")
async def resend_verification(payload: EmailRequest, request: Request, db: AsyncSession = Depends(get_db)):
    _check_browser_origin(request)
    email = str(payload.email).strip().lower()
    user = await db.scalar(select(User).where(func.lower(User.email) == email, User.is_active.is_(True)))
    if user is not None and not user.is_email_verified:
        recent = await db.scalar(select(AuthActionToken.id).where(
            AuthActionToken.user_id == user.id, AuthActionToken.purpose == "verify_email",
            AuthActionToken.created_at > datetime.now(timezone.utc) - timedelta(seconds=60)
        ).limit(1))
        if not recent:
            await _send_verification(db, user)
            await db.commit()
    return {"message": "Если аккаунт существует и email не подтверждён, письмо будет отправлено."}

@router.post("/password/forgot")
async def forgot_password(payload: EmailRequest, request: Request, db: AsyncSession = Depends(get_db)):
    _check_browser_origin(request)
    email = str(payload.email).strip().lower()
    user = await db.scalar(select(User).where(func.lower(User.email) == email, User.is_active.is_(True)))
    if user is not None:
        recent = await db.scalar(select(AuthActionToken.id).where(
            AuthActionToken.user_id == user.id, AuthActionToken.purpose == "reset_password",
            AuthActionToken.created_at > datetime.now(timezone.utc) - timedelta(seconds=60)
        ).limit(1))
        if not recent:
            raw = await _issue_action_token(db, user, "reset_password", 30)
            url = f"{settings.store_frontend_url.rstrip('/')}/account/reset-password?token={raw}"
            await send_email(user.email, "Восстановление пароля — ИГРУЛЯ",
                f"Для смены пароля перейдите по ссылке (действует 30 минут):\n{url}\n\nЕсли вы не запрашивали восстановление, проигнорируйте письмо.")
            await db.commit()
    return {"message": "Если аккаунт с таким email существует, инструкция будет отправлена."}

@router.post("/password/reset")
async def reset_password(payload: PasswordResetRequest, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    _check_browser_origin(request)
    now = datetime.now(timezone.utc)
    token = await db.scalar(select(AuthActionToken).where(
        AuthActionToken.token_hash == _token_digest(payload.token), AuthActionToken.purpose == "reset_password"
    ).with_for_update())
    if token is None or token.used_at is not None or token.expires_at <= now:
        raise HTTPException(status_code=400, detail="Ссылка восстановления недействительна или истекла")
    user = await db.scalar(select(User).where(User.id == token.user_id, User.is_active.is_(True)).with_for_update())
    if user is None:
        raise HTTPException(status_code=400, detail="Учётная запись недоступна")
    user.password_hash = hash_password(payload.password)
    user.is_email_verified = True  # successful reset proves control of the email inbox
    token.used_at = now
    sessions = (await db.execute(select(RefreshSession).where(RefreshSession.user_id == user.id, RefreshSession.revoked_at.is_(None)))).scalars().all()
    for session in sessions:
        session.revoked_at = now
    response.delete_cookie(REFRESH_COOKIE_NAME, path=f"{settings.api_v1_prefix}/auth", secure=True, httponly=True, samesite="lax")
    await db.commit()
    return {"reset": True, "message": "Пароль изменён. Войдите с новым паролем."}

@router.post("/login", response_model=TokenResponse)
async def login(payload: LoginRequest, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    _check_browser_origin(request)
    identifier = payload.identifier.strip()
    if "@" in identifier:
        condition = func.lower(User.email) == identifier.lower()
    else:
        phone = normalize_phone(identifier)
        condition = User.phone.in_(phone_lookup_variants(phone))
    result = await db.execute(select(User).where(condition, User.is_active.is_(True)))
    user = result.scalar_one_or_none()
    if user is None or not user.password_hash or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Неверные учётные данные")
    staff = await db.scalar(select(StaffAccount).where(StaffAccount.user_id == user.id, StaffAccount.is_active.is_(True)))
    if staff is None and user.email and not user.is_email_verified:
        raise HTTPException(status_code=403, detail="Подтвердите email по ссылке из письма")
    token, expires_in = create_access_token(str(user.id))
    await _issue_refresh_session(db, user, response)
    if staff is not None:
        db.add(AuditLog(actor_user_id=user.id, action="auth.login_succeeded", entity_type="staff_session",
                        entity_id=staff.id, details={"method": "password"},
                        ip_address=request.client.host if request.client else None))
    await db.commit()
    return TokenResponse(access_token=token, expires_in=expires_in)

@router.post("/refresh", response_model=TokenResponse)
async def refresh_access_token(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    _check_browser_origin(request)
    raw_token = request.cookies.get(REFRESH_COOKIE_NAME)
    if not raw_token:
        raise HTTPException(status_code=401, detail="Сессия истекла. Войдите снова")
    token_hash = hash_refresh_token(raw_token)
    session = await db.scalar(
        select(RefreshSession).where(RefreshSession.token_hash == token_hash).with_for_update()
    )
    now = datetime.now(timezone.utc)
    if session is None or session.revoked_at is not None or session.expires_at <= now:
        response.delete_cookie(REFRESH_COOKIE_NAME, path=f"{settings.api_v1_prefix}/auth", secure=True, httponly=True, samesite="lax")
        raise HTTPException(status_code=401, detail="Сессия истекла. Войдите снова")
    user = await db.scalar(select(User).where(User.id == session.user_id, User.is_active.is_(True)))
    staff = await db.scalar(select(StaffAccount.id).where(StaffAccount.user_id == session.user_id, StaffAccount.is_active.is_(True)))
    if user is None or (staff is None and user.email and not user.is_email_verified):
        session.revoked_at = now
        await db.commit()
        response.delete_cookie(REFRESH_COOKIE_NAME, path=f"{settings.api_v1_prefix}/auth", secure=True, httponly=True, samesite="lax")
        raise HTTPException(status_code=401, detail="Учётная запись недоступна или email не подтверждён")
    # Rotate on every use: the previous token becomes unusable immediately.
    session.revoked_at = now
    new_raw_token = create_refresh_token()
    new_session = RefreshSession(
        user_id=user.id,
        token_hash=hash_refresh_token(new_raw_token),
        expires_at=now + timedelta(days=settings.refresh_token_expire_days),
    )
    db.add(new_session)
    await db.flush()
    session.replaced_by_id = new_session.id
    await db.commit()
    _set_refresh_cookie(response, new_raw_token)
    access_token, expires_in = create_access_token(str(user.id))
    return TokenResponse(access_token=access_token, expires_in=expires_in)


@router.post("/logout", status_code=204)
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    _check_browser_origin(request)
    raw_token = request.cookies.get(REFRESH_COOKIE_NAME)
    if raw_token:
        session = await db.scalar(
            select(RefreshSession).where(RefreshSession.token_hash == hash_refresh_token(raw_token)).with_for_update()
        )
        if session is not None and session.revoked_at is None:
            session.revoked_at = datetime.now(timezone.utc)
            await db.commit()
    response.delete_cookie(REFRESH_COOKIE_NAME, path=f"{settings.api_v1_prefix}/auth", secure=True, httponly=True, samesite="lax")
    return None


@router.get("/me", response_model=UserResponse)
async def me(user: User = Depends(get_current_user)):
    return to_user_response(user)
