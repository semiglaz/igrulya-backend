from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    app_name: str = "IGRULYA API"
    app_env: str = "production"
    debug: bool = False
    api_docs_enabled: bool = False
    # Comma-separated CIDRs for the reverse proxies that set X-Forwarded-For.
    # Leave unset until the deployment's trusted ingress ranges are confirmed.
    trusted_proxy_ips: str = ""
    # Keep this stable across deployments; local/test can fall back to JWT_SECRET_KEY.
    mfa_encryption_key: str | None = None
    api_v1_prefix: str = "/api/v1"
    database_url: str
    db_echo: bool = False
    jwt_secret_key: str
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 30
    yookassa_shop_id: str | None = None
    yookassa_secret_key: str | None = None
    yookassa_return_url: str = "https://igrulyashop.ru/payment/result"
    yookassa_api_url: str = "https://api.yookassa.ru/v3"
    yookassa_timeout_seconds: int = 20
    # CDEK API v2.0. Credentials are issued after a CDEK integration agreement.
    cdek_client_id: str | None = None
    cdek_client_secret: str | None = None
    cdek_api_base_url: str = "https://api.cdek.ru/v2"
    cdek_timeout_seconds: int = 25
    cdek_webhook_url: str | None = None
    # Ozon Delivery API private application
    ozon_client_id: str | None = None
    ozon_client_secret: str | None = None
    ozon_scope: str = "delivery-api.all"
    ozon_oauth_url: str = "https://xapi.ozon.ru/oauth/token"
    ozon_delivery_api_url: str = "https://api-delivery.ozon.ru"
    ozon_timeout_seconds: int = 30
    # Existing active self-dropoff method in the Ozon Delivery account. If omitted,
    # the backend auto-selects only when exactly one active dropoff method exists.
    ozon_shipment_method_id: int | None = None
    # 5Post partner API v7.33
    fivepost_api_key: str | None = None
    fivepost_api_base_url: str = "https://api-omni.x5.ru"
    fivepost_timeout_seconds: int = 30
    fivepost_callback_token: str | None = None
    # 5Post self-dropoff: senderLocation is the partnerLocationId assigned at
    # warehouse registration; warehouse_id is the 5Post UUID returned by that API.
    fivepost_sender_location: str | None = None
    fivepost_warehouse_id: str | None = None
    fivepost_dropoff_point_id: str | None = None
    fivepost_vat_rate: int = -1
    # Self-dropoff CDEK point and agreed tariff for point-to-point delivery.
    cdek_shipment_point: str | None = None
    cdek_tariff_code: int | None = None
    # Sender details used to prefill carrier shipment requests in CRM.
    shipping_sender_company: str | None = None
    shipping_sender_name: str | None = None
    shipping_sender_phone: str | None = None
    shipping_sender_email: str | None = None
    shipping_sender_postal_code: str | None = None
    shipping_sender_region: str | None = None
    shipping_sender_city: str | None = None
    shipping_sender_address: str | None = None
    shipping_sender_warehouse_code: str | None = None
    yookassa_receipts_enabled: bool = True
    # YooKassa native receipts: VAT code 1 means "без НДС".
    yookassa_receipt_vat_code: int = 1
    # Payment is taken before dispatch/delivery; closing receipt is a separate workflow.
    yookassa_receipt_payment_mode: str = "full_prepayment"
    yookassa_receipt_payment_subject: str = "commodity"
    # Product images are stored in Amvera persistent storage (run.persistenceMount).
    media_storage_path: str = "/data/uploads"
    pickup_map_service_url: str | None = None  # Base URL of the existing pickup-map service (no path)
    pickup_map_service_token: str | None = None  # Shared secret for server-to-server map proxy
    api_public_base_url: str = "https://api.igrulyashop.ru"
    media_max_upload_bytes: int = 10 * 1024 * 1024
    # SMTP settings for email verification and password recovery.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from_email: str | None = None
    smtp_from_name: str = "ИГРУЛЯ"
    smtp_use_tls: bool = True
    store_frontend_url: str = "https://igrulyashop.ru"
    # Telegram notifications are processed inside the Backend application.
    telegram_bot_token: str | None = None
    telegram_admin_chat_ids: str = ""
    telegram_notifications_enabled: bool = True
    # New MAX support bot: leave blank to keep intake and delivery disabled.
    max_support_bot_token: str | None = None
    max_support_webhook_secret: str | None = None
    max_support_operator_ids: str = ""
    cors_allowed_origins: str = "https://igrulyashop.ru,https://www.igrulyashop.ru,https://admin.igrulyashop.ru"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()
