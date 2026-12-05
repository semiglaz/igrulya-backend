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
from pathlib import Path
from app.core.config import settings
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
from app.notifications.worker import run_forever as run_telegram_worker

log = logging.getLogger("igrulya.api")
telegram_worker_task: asyncio.Task | None = None

app = FastAPI(title=settings.app_name, version="0.7.1", debug=settings.debug)
allowed_origins = [origin.strip() for origin in settings.cors_allowed_origins.split(",") if origin.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "Origin"],
)
app.include_router(health_router)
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
    media_root = Path(settings.media_storage_path).resolve()
    target = (media_root / object_key).resolve()
    if media_root not in target.parents or not target.is_file():
        raise HTTPException(status_code=404, detail="Изображение не найдено")
    if object_key.startswith("reviews/"):
        # Review uploads remain private until the corresponding review is approved.
        async with SessionLocal() as session:
            reviews = (await session.execute(select(ProductReview))).scalars().all()
            public_keys = {str(item.get("url", "")).split("/media/", 1)[-1] for review in reviews if review.moderation_status == "published" for item in (review.media or [])}
            known_keys = {str(item.get("url", "")).split("/media/", 1)[-1] for review in reviews for item in (review.media or [])}
        if object_key not in public_keys:
            expected = hmac.new(settings.jwt_secret_key.encode("utf-8"), f"{object_key}:{expires}".encode("utf-8"), hashlib.sha256).hexdigest()
            if object_key not in known_keys or expires < int(time.time()) or expires > int(time.time()) + 900 or not sig or not hmac.compare_digest(sig, expected):
                raise HTTPException(status_code=404, detail="Материал отзыва не опубликован")
    return FileResponse(target, headers={"Cache-Control": "public, max-age=86400"})

@app.get("/")
async def root():
    return {"service": "igrulya-api", "status": "running", "docs": "/docs"}


@app.on_event("startup")
async def start_telegram_notifications():
    global telegram_worker_task
    if settings.telegram_notifications_enabled and settings.telegram_bot_token:
        telegram_worker_task = asyncio.create_task(run_telegram_worker(), name="telegram-notification-poller")
        log.info("Telegram notification poller scheduled in Backend process")
    elif settings.telegram_notifications_enabled:
        log.warning("Telegram notifications are enabled but TELEGRAM_BOT_TOKEN is not configured")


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
