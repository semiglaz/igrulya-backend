"""Add MAX support tickets and a durable delivery queue."""
from alembic import op
import sqlalchemy as sa

revision = "0025_max_support"
down_revision = "0024_product_old_price"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "support_tickets",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("max_user_id", sa.BigInteger(), nullable=False),
        sa.Column("first_message", sa.Text(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="open"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("status IN ('open', 'closed')", name="ck_support_tickets_status"),
    )
    op.create_index("ux_support_tickets_active_max_user", "support_tickets", ["max_user_id"],
                    unique=True, postgresql_where=sa.text("status = 'open'"))
    op.create_table(
        "max_support_receipts",
        sa.Column("message_id", sa.String(256), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "max_support_deliveries",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("operator_only", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_max_support_deliveries_pending", "max_support_deliveries", ["next_attempt_at", "id"],
                    postgresql_where=sa.text("body IS NOT NULL"))


def downgrade() -> None:
    op.drop_table("max_support_deliveries")
    op.drop_table("max_support_receipts")
    op.drop_table("support_tickets")
