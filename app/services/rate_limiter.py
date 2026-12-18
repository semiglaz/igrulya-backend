"""PostgreSQL-backed fixed-window request throttling without storing raw IDs/IPs."""
from datetime import datetime, timedelta, timezone
import hmac
import ipaddress
import math

from fastapi import HTTPException, Request
from sqlalchemy import case, delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.entities import RateLimitWindow


def rate_limit_key_hash(action: str, kind: str, subject: str) -> str:
    raw = f"{action}:{kind}:{subject}".encode("utf-8")
    return hmac.new(settings.jwt_secret_key.encode("utf-8"), raw, "sha256").hexdigest()


def trusted_client_ip(request: Request) -> str | None:
    """Use X-Forwarded-For only when the immediate peer is a configured proxy."""
    if request.client is None:
        return None
    configured = [part.strip() for part in settings.trusted_proxy_ips.split(",") if part.strip()]
    if not configured:
        return None
    try:
        networks = [ipaddress.ip_network(part, strict=False) for part in configured]
    except ValueError:
        # A bad deployment setting must not make public auth routes return 500.
        return None
    try:
        peer = ipaddress.ip_address(request.client.host)
    except ValueError:
        return None
    if not any(peer in network for network in networks):
        return None

    forwarded = request.headers.get("x-forwarded-for", "")
    try:
        chain = [ipaddress.ip_address(part.strip()) for part in forwarded.split(",") if part.strip()]
    except ValueError:
        # Count malformed forwarding metadata against the trusted peer bucket.
        return peer.compressed
    if not chain:
        return peer.compressed
    chain.append(peer)
    for candidate in reversed(chain):
        if any(candidate in network for network in networks):
            continue
        return candidate.compressed
    return peer.compressed


async def enforce_rate_limit(
    db: AsyncSession,
    request: Request,
    *,
    action: str,
    account: str | None = None,
    account_limit: int | None = None,
    account_period: timedelta | None = None,
    resource: str | None = None,
    resource_limit: int | None = None,
    resource_period: timedelta | None = None,
    ip_limit: int | None = None,
    ip_period: timedelta | None = None,
) -> None:
    """Atomically count account, resource and trusted-client buckets."""
    specs: list[tuple[str, int, timedelta]] = []
    if account is not None and account_limit is not None and account_period is not None:
        specs.append((rate_limit_key_hash(action, "account", account), account_limit, account_period))
    if resource is not None and resource_limit is not None and resource_period is not None:
        specs.append((rate_limit_key_hash(action, "resource", resource), resource_limit, resource_period))
    client_ip = trusted_client_ip(request)
    if client_ip is not None and ip_limit is not None and ip_period is not None:
        specs.append((rate_limit_key_hash(action, "ip", client_ip), ip_limit, ip_period))
    if not specs:
        return

    now = datetime.now(timezone.utc)
    blocked_retry_after = 0
    for key_hash, limit, period in specs:
        stale = RateLimitWindow.window_started_at <= now - period
        statement = insert(RateLimitWindow).values(
            key_hash=key_hash,
            window_started_at=now,
            request_count=1,
            updated_at=now,
        ).on_conflict_do_update(
            index_elements=[RateLimitWindow.key_hash],
            set_={
                "window_started_at": case(
                    (stale, now), else_=RateLimitWindow.window_started_at
                ),
                "request_count": case(
                    (stale, 1), else_=RateLimitWindow.request_count + 1
                ),
                "updated_at": now,
            },
        ).returning(RateLimitWindow.request_count, RateLimitWindow.window_started_at)
        result = await db.execute(statement)
        count, started_at = result.one()
        if count > limit:
            remaining = (started_at + period - now).total_seconds()
            blocked_retry_after = max(blocked_retry_after, math.ceil(remaining))

    await db.commit()
    if blocked_retry_after:
        raise HTTPException(
            status_code=429,
            detail="Слишком много запросов. Повторите позже.",
            headers={"Retry-After": str(max(1, blocked_retry_after))},
        )


async def prune_rate_limit_windows(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Bound the table by deleting counters idle for more than two days."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=2)
    result = await db.execute(
        delete(RateLimitWindow).where(RateLimitWindow.updated_at < cutoff)
    )
    await db.commit()
    return int(result.rowcount or 0)
