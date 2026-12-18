import enum
import uuid
from datetime import datetime
from decimal import Decimal
from sqlalchemy import (
    String, Text, Boolean, Integer, BigInteger, Numeric, DateTime, ForeignKey, UniqueConstraint,
    CheckConstraint, Index, Enum, JSON, func
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base, UUIDPrimaryKey, TimestampMixin

class OrderStatus(str, enum.Enum):
    NEW = "new"
    AWAITING_PAYMENT = "awaiting_payment"
    PAID = "paid"
    PROCESSING = "processing"
    READY_TO_SHIP = "ready_to_ship"
    SHIPPED = "shipped"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    WAITING_RESTOCK = "waiting_restock"
    PACKED = "packed"
    IN_TRANSIT = "in_transit"
    READY_FOR_PICKUP = "ready_for_pickup"

class PaymentStatus(str, enum.Enum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    CANCELED = "canceled"
    FAILED = "failed"
    PARTIALLY_REFUNDED = "partially_refunded"
    REFUNDED = "refunded"

class ShipmentStatus(str, enum.Enum):
    CREATED = "created"
    LABEL_CREATED = "label_created"
    HANDED_OVER = "handed_over"
    IN_TRANSIT = "in_transit"
    READY_FOR_PICKUP = "ready_for_pickup"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"

class User(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "users"
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    auth_token_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    is_phone_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_email_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Registration consents; columns are created by migration 0009.
    privacy_consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pdn_transfer_consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consent_policy_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    marketing_consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    referral_code: Mapped[str | None] = mapped_column(String(24), unique=True, nullable=True)
    __table_args__ = (
        CheckConstraint("phone IS NOT NULL OR email IS NOT NULL", name="ck_users_has_contact"),
        Index("uq_users_phone_not_null", "phone", unique=True, postgresql_where=phone.is_not(None)),
        Index("uq_users_email_not_null", func.lower(email), unique=True, postgresql_where=email.is_not(None)),
    )

class UserConsent(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "user_consents"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    consent_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    document_version: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    details: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    source: Mapped[str] = mapped_column(String(40), default="website", nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (CheckConstraint("action IN ('granted','withdrawn')", name="ck_user_consents_action"),)

class AuthActionToken(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "auth_action_tokens"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

class RateLimitWindow(Base):
    __tablename__ = "rate_limit_windows"
    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    request_count: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    __table_args__ = (Index("ix_rate_limit_windows_updated_at", "updated_at"),)

class RefreshSession(UUIDPrimaryKey, TimestampMixin, Base):
    """Rotating opaque refresh-token session; only a SHA-256 digest is stored."""
    __tablename__ = "refresh_sessions"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    replaced_by_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    mfa_verified: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)

class UserProfile(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "user_profiles"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), unique=True)
    first_name: Mapped[str | None] = mapped_column(String(100))
    last_name: Mapped[str | None] = mapped_column(String(100))
    middle_name: Mapped[str | None] = mapped_column(String(100))
    birth_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

class UserAddress(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "user_addresses"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    title: Mapped[str] = mapped_column(String(100))
    recipient_name: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str] = mapped_column(String(32))
    country: Mapped[str] = mapped_column(String(2), default="RU")
    region: Mapped[str | None] = mapped_column(String(120))
    city: Mapped[str] = mapped_column(String(120))
    postal_code: Mapped[str | None] = mapped_column(String(20))
    address_line: Mapped[str] = mapped_column(String(500))
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    __table_args__ = (
        Index(
            "uq_user_addresses_one_default_per_user", "user_id", unique=True,
            postgresql_where=is_default.is_(True),
        ),
    )

class Category(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "categories"
    parent_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    slug: Mapped[str] = mapped_column(String(180), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

class Product(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "products"
    category_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("categories.id", ondelete="RESTRICT"))
    name: Mapped[str] = mapped_column(String(250), nullable=False)
    article: Mapped[str | None] = mapped_column(String(80))
    description: Mapped[str | None] = mapped_column(Text)
    retail_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    old_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    purchase_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    # Shipping measurements: weight in grams, dimensions in centimeters.
    weight_grams: Mapped[int | None] = mapped_column(Integer)
    length_cm: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    width_cm: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    height_cm: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    currency: Mapped[str] = mapped_column(String(3), default="RUB", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    images: Mapped[list["ProductImage"]] = relationship(back_populates="product", cascade="save-update, merge")
    __table_args__ = (
        CheckConstraint("retail_price >= 0", name="ck_products_retail_price_nonnegative"),
        CheckConstraint("old_price IS NULL OR (old_price > 0 AND old_price > retail_price)", name="ck_products_old_price_gt_retail_price"),
        CheckConstraint("purchase_price IS NULL OR purchase_price >= 0", name="ck_products_purchase_price_nonnegative"),
        CheckConstraint("weight_grams IS NULL OR weight_grams > 0", name="ck_products_weight_positive"),
        CheckConstraint("length_cm IS NULL OR length_cm > 0", name="ck_products_length_positive"),
        CheckConstraint("width_cm IS NULL OR width_cm > 0", name="ck_products_width_positive"),
        CheckConstraint("height_cm IS NULL OR height_cm > 0", name="ck_products_height_positive"),
        Index("uq_products_article_not_null", "article", unique=True, postgresql_where=article.is_not(None)),
    )

class ProductImage(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "product_images"
    product: Mapped["Product"] = relationship(back_populates="images")
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), index=True)
    object_key: Mapped[str] = mapped_column(String(1024), unique=True, nullable=False)
    original_filename: Mapped[str | None] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(120))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    alt_text: Mapped[str | None] = mapped_column(String(250))

class ProductReview(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "product_reviews"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), index=True)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), index=True)
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    media: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    moderation_status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False, index=True)
    publication_consent: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    public_display_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    moderation_note: Mapped[str | None] = mapped_column(String(500))
    moderated_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    moderated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("rating >= 1 AND rating <= 5", name="ck_product_reviews_rating"),
        UniqueConstraint("user_id", "order_id", "product_id", name="uq_product_review_user_order_product"),
    )

class ReviewMediaUpload(UUIDPrimaryKey, Base):
    __tablename__ = "review_media_uploads"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"), nullable=False)
    review_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("product_reviews.id", ondelete="SET NULL"), nullable=True
    )
    object_key: Mapped[str] = mapped_column(String(1024), unique=True, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    __table_args__ = (
        CheckConstraint("size_bytes > 0", name="ck_review_media_uploads_size_positive"),
        Index("ix_review_media_uploads_user_created", "user_id", "created_at"),
        Index("ix_review_media_uploads_order_product", "order_id", "product_id"),
    )

class Cart(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "carts"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), unique=True)

class CartItem(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "cart_items"
    cart_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("carts.id", ondelete="CASCADE"), index=True)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    __table_args__ = (CheckConstraint("quantity > 0", name="ck_cart_items_quantity_positive"), UniqueConstraint("cart_id", "product_id"))

class Order(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "orders"
    order_number: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    status: Mapped[OrderStatus] = mapped_column(Enum(OrderStatus, name="order_status"), default=OrderStatus.NEW, nullable=False)
    payment_status: Mapped[PaymentStatus] = mapped_column(Enum(PaymentStatus, name="payment_status"), default=PaymentStatus.PENDING, nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(12,2), nullable=False)
    discount_total: Mapped[Decimal] = mapped_column(Numeric(12,2), default=0, nullable=False)
    bonus_spent_total: Mapped[Decimal] = mapped_column(Numeric(12,2), default=0, server_default="0.00", nullable=False)
    cashback_rate_snapshot: Mapped[Decimal | None] = mapped_column(Numeric(5,2), nullable=True)
    delivery_total: Mapped[Decimal] = mapped_column(Numeric(12,2), default=0, nullable=False)
    grand_total: Mapped[Decimal] = mapped_column(Numeric(12,2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="RUB", nullable=False)
    customer_name_snapshot: Mapped[str] = mapped_column(String(200), nullable=False)
    customer_phone_snapshot: Mapped[str] = mapped_column(String(32), nullable=False)
    customer_email_snapshot: Mapped[str | None] = mapped_column(String(320))
    return_memo_email_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivery_provider: Mapped[str | None] = mapped_column(String(40))
    delivery_point_code_snapshot: Mapped[str | None] = mapped_column(String(100))
    delivery_address_snapshot: Mapped[dict | None] = mapped_column(JSON)
    promo_code_snapshot: Mapped[str | None] = mapped_column(String(40))
    reserve_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("subtotal >= 0 AND discount_total >= 0 AND delivery_total >= 0 AND grand_total >= 0", name="ck_orders_amounts_nonnegative"),
    )

class OrderItem(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "order_items"
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), index=True)
    product_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("products.id", ondelete="SET NULL"))
    product_name_snapshot: Mapped[str] = mapped_column(String(250), nullable=False)
    article_snapshot: Mapped[str | None] = mapped_column(String(80))
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12,2), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    line_total: Mapped[Decimal] = mapped_column(Numeric(12,2), nullable=False)
    __table_args__ = (
        CheckConstraint("unit_price >= 0 AND quantity > 0 AND line_total >= 0", name="ck_order_items_values_valid"),
    )

class OrderStatusHistory(UUIDPrimaryKey, Base):
    __tablename__ = "order_status_history"
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), index=True)
    old_status: Mapped[str | None] = mapped_column(String(40))
    new_status: Mapped[str] = mapped_column(String(40), nullable=False)
    comment: Mapped[str | None] = mapped_column(Text)
    changed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class Payment(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "payments"
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), index=True)
    provider: Mapped[str] = mapped_column(String(40), default="yookassa", nullable=False)
    provider_payment_id: Mapped[str | None] = mapped_column(String(150), unique=True)
    idempotency_key: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    status: Mapped[PaymentStatus] = mapped_column(Enum(PaymentStatus, name="payment_status", create_type=False), default=PaymentStatus.PENDING, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12,2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="RUB", nullable=False)
    confirmation_url: Mapped[str | None] = mapped_column(Text)
    raw_response: Mapped[dict | None] = mapped_column(JSON)
    provider_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    provider_status_cache: Mapped[dict | None] = mapped_column(JSON, nullable=True)

class PaymentEvent(UUIDPrimaryKey, Base):
    __tablename__ = "payment_events"
    payment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("payments.id", ondelete="RESTRICT"), index=True)
    provider_event_id: Mapped[str | None] = mapped_column(String(180), unique=True)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class Refund(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "refunds"
    payment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("payments.id", ondelete="RESTRICT"), index=True)
    provider_refund_id: Mapped[str | None] = mapped_column(String(150), unique=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(12,2), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    raw_response: Mapped[dict | None] = mapped_column(JSON)
    request_payload: Mapped[dict | None] = mapped_column(JSON)

class FiscalReceipt(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "fiscal_receipts"
    payment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("payments.id", ondelete="RESTRICT"), index=True)
    provider: Mapped[str] = mapped_column(String(80), nullable=False)
    provider_receipt_id: Mapped[str | None] = mapped_column(String(150), unique=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(100), unique=True)
    receipt_type: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="pending", nullable=False)
    fiscal_document_number: Mapped[str | None] = mapped_column(String(80))
    fiscal_sign: Mapped[str | None] = mapped_column(String(120))
    fiscal_storage_number: Mapped[str | None] = mapped_column(String(80))
    receipt_url: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict | None] = mapped_column(JSON)

class Warehouse(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "warehouses"
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    code: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

class StockBalance(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "stock_balances"
    warehouse_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("warehouses.id", ondelete="RESTRICT"))
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    quantity: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reserved_quantity: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    __table_args__ = (
        UniqueConstraint("warehouse_id", "product_id"),
        CheckConstraint("quantity >= 0 AND reserved_quantity >= 0 AND reserved_quantity <= quantity", name="ck_stock_balance_valid"),
    )

class StockMovement(UUIDPrimaryKey, Base):
    __tablename__ = "stock_movements"
    warehouse_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("warehouses.id", ondelete="RESTRICT"))
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    movement_type: Mapped[str] = mapped_column(String(40), nullable=False)
    quantity_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    source_type: Mapped[str | None] = mapped_column(String(40))
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class StockReservation(UUIDPrimaryKey, Base):
    __tablename__ = "stock_reservations"
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), index=True)
    warehouse_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("warehouses.id", ondelete="RESTRICT"))
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(30), default="active", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (CheckConstraint("quantity > 0", name="ck_stock_reservation_positive"),)

class Supplier(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "suppliers"
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    contact_name: Mapped[str | None] = mapped_column(String(150))
    phone: Mapped[str | None] = mapped_column(String(32))
    email: Mapped[str | None] = mapped_column(String(320))
    notes: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

class PurchaseOrder(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "purchase_orders"
    supplier_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("suppliers.id", ondelete="RESTRICT"))
    warehouse_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("warehouses.id", ondelete="RESTRICT"))
    status: Mapped[str] = mapped_column(String(30), default="draft", nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12,2), default=0, nullable=False)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

class PurchaseItem(UUIDPrimaryKey, Base):
    __tablename__ = "purchase_items"
    purchase_order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("purchase_orders.id", ondelete="RESTRICT"), index=True)
    product_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("products.id", ondelete="RESTRICT"))
    quantity_ordered: Mapped[int] = mapped_column(Integer, nullable=False)
    quantity_received: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    unit_cost: Mapped[Decimal] = mapped_column(Numeric(12,2), nullable=False)
    __table_args__ = (CheckConstraint("quantity_ordered > 0 AND quantity_received >= 0 AND quantity_received <= quantity_ordered AND unit_cost >= 0", name="ck_purchase_item_valid"),)

class LoyaltyLevel(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "loyalty_levels"
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    cashback_percent: Mapped[Decimal] = mapped_column(Numeric(5,2), nullable=False)
    min_spend: Mapped[Decimal] = mapped_column(Numeric(12,2), default=0, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

class LoyaltyAccount(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "loyalty_accounts"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), unique=True)
    level_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("loyalty_levels.id", ondelete="SET NULL"))
    balance: Mapped[Decimal] = mapped_column(Numeric(12,2), default=0, nullable=False)

class BonusTransaction(UUIDPrimaryKey, Base):
    __tablename__ = "bonus_transactions"
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("loyalty_accounts.id", ondelete="RESTRICT"), index=True)
    transaction_type: Mapped[str] = mapped_column(String(30), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12,2), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_type: Mapped[str | None] = mapped_column(String(40))
    source_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class Referral(UUIDPrimaryKey, Base):
    __tablename__ = "referrals"
    referrer_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    invited_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), unique=True)
    referral_code: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(30), default="registered", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class PromoCode(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "promo_codes"
    # NULL owner means a store-wide CRM promo code usable by any customer.
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True, nullable=True)
    code: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    # Kept for backward compatibility with existing referral coupons; for CRM codes
    # this column stores the numeric discount value and discount_type determines units.
    discount_percent: Mapped[Decimal] = mapped_column(Numeric(12,2), nullable=False)
    discount_type: Mapped[str] = mapped_column(String(20), default="percent", nullable=False)
    promo_type: Mapped[str] = mapped_column(String(30), nullable=False)
    source_referral_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("referrals.id", ondelete="SET NULL"))
    used_order_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("orders.id", ondelete="SET NULL"), unique=True)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

class AppSetting(Base, TimestampMixin):
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(String(500), nullable=False)


class PromoCodeUsage(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "promo_code_usages"
    promo_code_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("promo_codes.id", ondelete="RESTRICT"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), unique=True, index=True)
    __table_args__ = (UniqueConstraint("promo_code_id", "user_id", name="uq_promo_code_usage_user"),)


class Shipment(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "shipments"
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id", ondelete="RESTRICT"), index=True)
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    provider_shipment_id: Mapped[str | None] = mapped_column(String(150))
    tracking_number: Mapped[str | None] = mapped_column(String(120))
    status: Mapped[ShipmentStatus] = mapped_column(Enum(ShipmentStatus, name="shipment_status"), default=ShipmentStatus.CREATED, nullable=False)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(12,2))
    recipient_snapshot: Mapped[dict | None] = mapped_column(JSON)
    # Carrier handover point/mode; separate from the recipient's destination PVZ.
    sender_pickup_point_snapshot: Mapped[dict | None] = mapped_column(JSON)
    # Automatic registration at the selected carrier after successful payment.
    auto_dispatch_status: Mapped[str] = mapped_column(String(32), default="manual", server_default="manual", nullable=False)
    auto_dispatch_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    auto_dispatch_error: Mapped[str | None] = mapped_column(Text)
    auto_dispatch_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

class ShipmentEvent(UUIDPrimaryKey, Base):
    __tablename__ = "shipment_events"
    shipment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("shipments.id", ondelete="RESTRICT"), index=True)
    provider_event_id: Mapped[str | None] = mapped_column(String(180), unique=True)
    provider_status: Mapped[str | None] = mapped_column(String(100))
    normalized_status: Mapped[str] = mapped_column(String(40), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    location: Mapped[str | None] = mapped_column(String(250))
    event_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class Notification(UUIDPrimaryKey, Base):
    __tablename__ = "notifications"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    notification_type: Mapped[str] = mapped_column(String(50), nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class StaffAccount(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "staff_accounts"
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), unique=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    two_factor_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    two_factor_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    two_factor_pending_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    two_factor_last_used_step: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

class StaffMfaRecoveryCode(UUIDPrimaryKey, Base):
    __tablename__ = "staff_mfa_recovery_codes"
    staff_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("staff_accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class Role(UUIDPrimaryKey, TimestampMixin, Base):
    __tablename__ = "roles"
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)

class Permission(UUIDPrimaryKey, Base):
    __tablename__ = "permissions"
    code: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)

class StaffRole(UUIDPrimaryKey, Base):
    __tablename__ = "staff_roles"
    staff_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff_accounts.id", ondelete="RESTRICT"))
    role_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roles.id", ondelete="RESTRICT"))
    __table_args__ = (UniqueConstraint("staff_id", "role_id"),)

class RolePermission(UUIDPrimaryKey, Base):
    __tablename__ = "role_permissions"
    role_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("roles.id", ondelete="RESTRICT"))
    permission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("permissions.id", ondelete="RESTRICT"))
    __table_args__ = (UniqueConstraint("role_id", "permission_id"),)

class AuditLog(UUIDPrimaryKey, Base):
    __tablename__ = "audit_logs"
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    details: Mapped[dict | None] = mapped_column(JSON)
    ip_address: Mapped[str | None] = mapped_column(String(45))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

class NotificationEvent(UUIDPrimaryKey, Base):
    __tablename__ = "notification_events"
    event_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    dedupe_key: Mapped[str] = mapped_column(String(180), unique=True, nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    recipient_chat_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    fanout_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)


class NotificationDelivery(UUIDPrimaryKey, Base):
    __tablename__ = "notification_deliveries"
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("notification_events.id", ondelete="CASCADE"), nullable=False, index=True)
    chat_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    __table_args__ = (UniqueConstraint("event_id", "chat_id", name="uq_notification_delivery_event_chat"),)

