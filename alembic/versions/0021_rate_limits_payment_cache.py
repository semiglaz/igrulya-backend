"""Persist auth throttles and cache public payment status checks."""
from alembic import op
import sqlalchemy as sa

revision = "0021_rate_limits_payment_cache"
down_revision = "0020_review_media_uploads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rate_limit_windows",
        sa.Column("key_hash", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_count", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_rate_limit_windows_updated_at", "rate_limit_windows", ["updated_at"]
    )
    op.add_column(
        "payments", sa.Column("provider_checked_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("payments", sa.Column("provider_status_cache", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("payments", "provider_status_cache")
    op.drop_column("payments", "provider_checked_at")
    op.drop_index("ix_rate_limit_windows_updated_at", table_name="rate_limit_windows")
    op.drop_table("rate_limit_windows")
