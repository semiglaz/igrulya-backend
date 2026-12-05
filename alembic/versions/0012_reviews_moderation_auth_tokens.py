"""Add review media/moderation and one-time auth tokens."""
from alembic import op
import sqlalchemy as sa

revision = "0012_reviews_auth_tokens"
down_revision = "0011_crm_promos_cb"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.add_column("product_reviews", sa.Column("media", sa.JSON(), server_default="[]", nullable=False))
    op.add_column("product_reviews", sa.Column("moderation_status", sa.String(length=20), server_default="published", nullable=False))
    op.add_column("product_reviews", sa.Column("moderation_note", sa.String(length=500), nullable=True))
    op.add_column("product_reviews", sa.Column("moderated_by", sa.UUID(), nullable=True))
    op.add_column("product_reviews", sa.Column("moderated_at", sa.DateTime(timezone=True), nullable=True))
    op.create_foreign_key("fk_product_reviews_moderated_by_users", "product_reviews", "users", ["moderated_by"], ["id"], ondelete="SET NULL")
    op.create_index("ix_product_reviews_moderation_status", "product_reviews", ["moderation_status"])
    # Existing reviews remain visible; only new submissions require moderation.
    op.create_table(
        "auth_action_tokens",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("purpose", sa.String(length=32), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("token_hash", name="uq_auth_action_tokens_token_hash"),
    )
    op.create_index("ix_auth_action_tokens_user_id", "auth_action_tokens", ["user_id"])
    op.create_index("ix_auth_action_tokens_purpose", "auth_action_tokens", ["purpose"])
    op.create_index("ix_auth_action_tokens_expires_at", "auth_action_tokens", ["expires_at"])

def downgrade() -> None:
    op.drop_table("auth_action_tokens")
    op.drop_index("ix_product_reviews_moderation_status", table_name="product_reviews")
    op.drop_constraint("fk_product_reviews_moderated_by_users", "product_reviews", type_="foreignkey")
    op.drop_column("product_reviews", "moderated_at")
    op.drop_column("product_reviews", "moderated_by")
    op.drop_column("product_reviews", "moderation_note")
    op.drop_column("product_reviews", "moderation_status")
    op.drop_column("product_reviews", "media")
