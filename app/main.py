import asyncio
import logging
import hmac
import hashlib
import time
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi import HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import select
from pathlib import Path, PurePosixPath
from app.core.config import settings
from app.core.request_size_limit import RequestBodySizeLimitMiddleware
from app.core.security_headers import SecurityHeadersMiddleware
from app.api.max_support import router as max_support_router
from app.notifications.max_support_worker import run_forever as run_max_support_worker
from app.api.health import router as health_router
from app.api.auth import router as auth_router
from app.api.catalog import router as catalog_router
from app.api.admin import router as admin_router
from app.api.cart import router as cart_router
from app.api.checkout import router as checkout_router
from app.api.payments import router as payments_router
from app.api.fulfillment import router as fulfillment_router
from app.api.shipping import router as shipping_router, public_router as carrier_webhooks_router
from app.api.admin_orders import router as admin_orders_router
from app.api.admin_customers import router as admin_customers_router
from app.api.admin_finance import router as admin_finance_router
from app.api.admin_refunds import router as admin_refunds_router
from app.api.admin_audit import router as admin_audit_router
from app.api.admin_loyalty import router as admin_loyalty_router
from app.api.customer import router as customer_router
from app.api.addresses import router as addresses_router
from app.db import SessionLocal
from app.models.entities import ProductReview
from app.services.rbac import seed_rbac
from app.services.review_media import delete_expired_unclaimed_review_media
from app.services.rate_limiter import prune_rate_limit_windows
from app.notifications.worker import run_forever as run_telegram_worker

log = logging.getLogger("igrulya.api")
telegram_worker_task: asyncio.Task | None = None
review_media_cleanup_task: asyncio.Task | None = None
max_support_worker_task: asyncio.Task | None = None

_docs_enabled = (
    settings.api_docs_enabled
    and settings.app_env.strip().lower() in {"dev", "development", "test"}
)
app = FastAPI(
    title=settings.app_name,
    version="0.7.1",
    debug=settings.debug,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)
# Keep CORS outside this middleware so browsers can read early 413 responses.
app.add_middleware(RequestBodySizeLimitMiddleware)
allowed_origins = [origin.strip() for origin in settings.cors_allowed_origins.split(",") if origin.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "Origin"],
)
app.add_middleware(SecurityHeadersMiddleware)
app.include_router(health_router)
app.include_router(max_support_router, prefix=settings.api_v1_prefix)
app.include_router(auth_router, prefix=settings.api_v1_prefix)
app.include_router(catalog_router, prefix=settings.api_v1_prefix)
app.include_router(admin_router, prefix=settings.api_v1_prefix)
app.include_router(admin_orders_router, prefix=settings.api_v1_prefix)
app.include_router(admin_customers_router, prefix=settings.api_v1_prefix)
app.include_router(admin_finance_router, prefix=settings.api_v1_prefix)
app.include_router(admin_refunds_router, prefix=settings.api_v1_prefix)
app.include_router(admin_audit_router, prefix=settings.api_v1_prefix)
app.include_router(admin_loyalty_router, prefix=settings.api_v1_prefix)
app.include_router(customer_router, prefix=settings.api_v1_prefix)
app.include_router(addresses_router, prefix=settings.api_v1_prefix)
app.include_router(cart_router, prefix=settings.api_v1_prefix)
app.include_router(checkout_router, prefix=settings.api_v1_prefix)
app.include_router(payments_router, prefix=settings.api_v1_prefix)
app.include_router(fulfillment_router, prefix=settings.api_v1_prefix)
app.include_router(shipping_router, prefix=settings.api_v1_prefix)
app.include_router(carrier_webhooks_router, prefix=settings.api_v1_prefix)


@app.on_event("startup")
async def initialize_rbac_permissions():
    # Add newly introduced permissions to existing role assignments safely.
    async with SessionLocal() as session:
        await seed_rbac(session)


@app.get("/media/{object_key:path}", include_in_schema=False)
async def get_media(object_key: str, expires: int = 0, sig: str = ""):
    # Serve only files under the configured persistent directory.
    raw_parts = object_key.split("/")
    if (
        not object_key
        or "\\" in object_key
        or "\x00" in object_key
        or object_key.startswith("/")
        or any(part in {"", ".", ".."} for part in raw_parts)
    ):
        raise HTTPException(status_code=404, detail="Изображение не найдено")
    canonical_key = PurePosixPath(object_key).as_posix()
    if canonical_key != object_key:
        raise HTTPException(status_code=404, detail="Изображение не найдено")
    media_root = Path(settings.media_storage_path).resolve()
    target = (media_root / canonical_key).resolve()
    if media_root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Изображение не найдено")
    is_public_review = False
    if canonical_key.startswith("reviews/"):
        # Review uploads remain private until the corresponding review is approved.
        async with SessionLocal() as session:
            reviews = (await session.execute(select(ProductReview))).scalars().all()
            public_keys = {
                str(item.get("url", "")).split("/media/", 1)[-1]
                for review in reviews
                if review.moderation_status == "published"
                for item in (review.media or [])
            }
            known_keys = {
                str(item.get("url", "")).split("/media/", 1)[-1]
                for review in reviews
                for item in (review.media or [])
            }
        is_public_review = canonical_key in public_keys
        if not is_public_review:
            expected = hmac.new(
                settings.jwt_secret_key.encode("utf-8"),
                f"{canonical_key}:{expires}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if (
                canonical_key not in known_keys
                or expires < int(time.time())
                or expires > int(time.time()) + 900
                or not sig
                or not hmac.compare_digest(sig, expected)
            ):
                raise HTTPException(status_code=404, detail="Материал отзыва не опубликован")
    is_private_review = canonical_key.startswith("reviews/") and not is_public_review
    cache_control = (
        "private, no-store" if is_private_review else "public, max-age=86400"
    )
    return FileResponse(target, headers={"Cache-Control": cache_control})

@app.get("/")
async def root():
    result = {"service": "igrulya-api", "status": "running"}
    if _docs_enabled:
        result["docs"] = "/docs"
    return result


@app.on_event("startup")
async def start_telegram_notifications():
    global telegram_worker_task
    if settings.telegram_notifications_enabled and settings.telegram_bot_token:
        telegram_worker_task = asyncio.create_task(run_telegram_worker(), name="telegram-notification-poller")
        log.info("Telegram notification poller scheduled in Backend process")
    elif settings.telegram_notifications_enabled:
        log.warning("Telegram notifications are enabled but TELEGRAM_BOT_TOKEN is not configured")


async def _run_review_media_cleanup() -> None:
    while True:
        try:
            async with SessionLocal() as session:
                removed = await delete_expired_unclaimed_review_media(
                    session, settings.media_storage_path
                )
                pruned = await prune_rate_limit_windows(session)
                if removed:
                    log.info("Removed %s expired unclaimed review-media uploads", removed)
                if pruned:
                    log.info("Pruned %s expired rate-limit windows", pruned)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Review-media cleanup failed")
        await asyncio.sleep(60 * 60)


@app.on_event("startup")
async def start_review_media_cleanup():
    global review_media_cleanup_task
    review_media_cleanup_task = asyncio.create_task(
        _run_review_media_cleanup(), name="review-media-cleanup"
    )


@app.on_event("shutdown")
async def stop_telegram_notifications():
    global telegram_worker_task
    if telegram_worker_task is not None:
        telegram_worker_task.cancel()
        try:
            await telegram_worker_task
        except asyncio.CancelledError:
            pass
        telegram_worker_task = None


@app.on_event("shutdown")
async def stop_review_media_cleanup():
    global review_media_cleanup_task
    if review_media_cleanup_task is not None:
        review_media_cleanup_task.cancel()
        try:
            await review_media_cleanup_task
        except asyncio.CancelledError:
            pass
        review_media_cleanup_task = None


@app.on_event("startup")
async def start_max_support():
    global max_support_worker_task
    if settings.max_support_bot_token and len(settings.max_support_webhook_secret or "") >= 24:
        max_support_worker_task = asyncio.create_task(run_max_support_worker(), name="max-support-outbox")


@app.on_event("shutdown")
async def stop_max_support():
    if max_support_worker_task is not None:
        max_support_worker_task.cancel()
        try:
            await max_support_worker_task
        except asyncio.CancelledError:
            pass
