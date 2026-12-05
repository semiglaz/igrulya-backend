"""Referral promo codes and expanded pickup order statuses."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0008_referrals_promo_status"
down_revision = "0007_refresh_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing enum values are retained for historical orders.
    op.execute("ALTER TYPE order_status ADD VALUE IF NOT EXISTS 'PACKED'")
    op.execute("ALTER TYPE order_status ADD VALUE IF NOT EXISTS 'IN_TRANSIT'")
    op.execute("ALTER TYPE order_status ADD VALUE IF NOT EXISTS 'READY_FOR_PICKUP'")

    op.add_column("users", sa.Column("referral_code", sa.String(length=24), nullable=True))
    op.create_unique_constraint("uq_users_referral_code", "users", ["referral_code"])
    op.add_column("orders", sa.Column("promo_code_snapshot", sa.String(length=40), nullable=True))

    # A personal referral code can be used by many invited users.
    op.drop_constraint("referrals_referral_code_key", "referrals", type_="unique")
    op.create_index("ix_referrals_referral_code", "referrals", ["referral_code"], unique=False)

    op.create_table(
        "promo_codes",
        sa.Column("owner_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("code", sa.String(length=40), nullable=False),
        sa.Column("discount_percent", sa.Numeric(precision=5, scale=2), nullable=False),
        sa.Column("promo_type", sa.String(length=30), nullable=False),
        sa.Column("source_referral_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("used_order_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["source_referral_id"], ["referrals.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["used_order_id"], ["orders.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code", name="uq_promo_codes_code"),
        sa.UniqueConstraint("used_order_id", name="uq_promo_codes_used_order_id"),
    )
    op.create_index("ix_promo_codes_owner_user_id", "promo_codes", ["owner_user_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_promo_codes_owner_user_id", table_name="promo_codes")
    op.drop_table("promo_codes")
    op.drop_index("ix_referrals_referral_code", table_name="referrals")
    op.create_unique_constraint("referrals_referral_code_key", "referrals", ["referral_code"])
    op.drop_column("orders", "promo_code_snapshot")
    op.drop_constraint("uq_users_referral_code", "users", type_="unique")
    op.drop_column("users", "referral_code")
    # PostgreSQL enum labels are intentionally not removed; removing them can
    # invalidate rows and is not supported safely by this downgrade.
