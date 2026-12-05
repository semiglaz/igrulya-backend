"""Add CRM promo scheduling and configurable cashback rate."""
from alembic import op
import sqlalchemy as sa

revision = "0011_crm_promos_cb"
down_revision = "0010_default_loyalty_level"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.alter_column("promo_codes", "owner_user_id", existing_type=sa.UUID(), nullable=True)
    op.add_column("promo_codes", sa.Column("discount_type", sa.String(length=20), server_default="percent", nullable=False))
    op.add_column("promo_codes", sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("promo_codes", sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True))
    op.alter_column("promo_codes", "discount_percent", existing_type=sa.Numeric(5, 2), type_=sa.Numeric(12, 2), existing_nullable=False)
    op.add_column("orders", sa.Column("cashback_rate_snapshot", sa.Numeric(5, 2), nullable=True))
    op.create_table(
        "promo_code_usages",
        sa.Column("promo_code_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("order_id", sa.UUID(), nullable=False),
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["promo_code_id"], ["promo_codes.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="RESTRICT"),
        sa.UniqueConstraint("promo_code_id", "user_id", name="uq_promo_code_usage_user"),
        sa.UniqueConstraint("order_id"),
    )
    op.create_index("ix_promo_code_usages_promo_code_id", "promo_code_usages", ["promo_code_id"])
    op.create_index("ix_promo_code_usages_user_id", "promo_code_usages", ["user_id"])
    op.create_index("ix_promo_code_usages_order_id", "promo_code_usages", ["order_id"])
    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(length=100), primary_key=True),
        sa.Column("value", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

def downgrade() -> None:
    op.drop_table("app_settings")
    op.drop_table("promo_code_usages")
    op.drop_column("orders", "cashback_rate_snapshot")
    op.drop_column("promo_codes", "ends_at")
    op.drop_column("promo_codes", "starts_at")
    op.drop_column("promo_codes", "discount_type")
    op.alter_column("promo_codes", "discount_percent", existing_type=sa.Numeric(12, 2), type_=sa.Numeric(5, 2), existing_nullable=False)
    op.alter_column("promo_codes", "owner_user_id", existing_type=sa.UUID(), nullable=False)
