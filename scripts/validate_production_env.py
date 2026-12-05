import os
import sys
from urllib.parse import urlparse

def main():
    errors = []
    required = ["DATABASE_URL", "JWT_SECRET_KEY", "YOOKASSA_SHOP_ID", "YOOKASSA_SECRET_KEY", "YOOKASSA_RETURN_URL", "API_PUBLIC_BASE_URL"]
    for key in required:
        if not os.getenv(key, "").strip():
            errors.append(f"Не задана переменная {key}")
    if os.getenv("APP_ENV", "").lower() != "production":
        errors.append("APP_ENV должен быть production")
    if os.getenv("DEBUG", "false").lower() in {"1", "true", "yes", "on"}:
        errors.append("DEBUG должен быть false")
    secret = os.getenv("JWT_SECRET_KEY", "")
    if secret and len(secret) < 32:
        errors.append("JWT_SECRET_KEY должен содержать не менее 32 символов")
    db_url = os.getenv("DATABASE_URL", "")
    if db_url and not db_url.startswith("postgresql+asyncpg://"):
        errors.append("DATABASE_URL должен использовать postgresql+asyncpg://")
    for key in ("YOOKASSA_RETURN_URL", "API_PUBLIC_BASE_URL"):
        value = os.getenv(key, "")
        if value and urlparse(value).scheme != "https":
            errors.append(f"{key} должен использовать HTTPS")
    media_path = os.getenv("MEDIA_STORAGE_PATH", "/data/uploads").strip()
    if not media_path.startswith("/"):
        errors.append("MEDIA_STORAGE_PATH должен быть абсолютным путём внутри постоянного хранилища Amvera (например, /data/uploads)")
    if not media_path.startswith("/data/"):
        errors.append("MEDIA_STORAGE_PATH должен находиться внутри /data, чтобы файлы переживали пересборку")
    if os.getenv("YOOKASSA_RECEIPTS_ENABLED", "true").lower() not in {"1", "true", "yes", "on"}:
        errors.append("YOOKASSA_RECEIPTS_ENABLED должен быть true для production")
    if errors:
        print("Production preflight: FAILED")
        for error in errors: print(f"- {error}")
        return 1
    print("Production preflight: OK (secrets were not displayed)")
    return 0

if __name__ == "__main__":
    sys.exit(main())
