"""Track and limit customer review-media uploads."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0020_review_media_uploads"
down_revision = "0019_auth_token_version"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "review_media_uploads",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("product_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("products.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("review_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("product_reviews.id", ondelete="SET NULL"), nullable=True),
        sa.Column("object_key", sa.String(length=1024), nullable=False, unique=True),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("size_bytes > 0", name="ck_review_media_uploads_size_positive"),
    )
    op.create_index(
        "ix_review_media_uploads_user_created", "review_media_uploads", ["user_id", "created_at"]
    )
    op.create_index(
        "ix_review_media_uploads_order_product", "review_media_uploads", ["order_id", "product_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_review_media_uploads_order_product", table_name="review_media_uploads")
    op.drop_index("ix_review_media_uploads_user_created", table_name="review_media_uploads")
    op.drop_table("review_media_uploads")
