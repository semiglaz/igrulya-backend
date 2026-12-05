"""Add versioned consent ledger and review publication permissions."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0018_legal_consents_reviews"
down_revision = "0017_order_bonus_spent_total"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.add_column("users", sa.Column("marketing_consent_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("product_reviews", sa.Column("publication_consent", sa.JSON(), nullable=True))
    op.add_column("product_reviews", sa.Column("public_display_name", sa.String(length=80), nullable=True))
    op.add_column("orders", sa.Column("return_memo_email_sent_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "user_consents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("consent_type", sa.String(length=40), nullable=False),
        sa.Column("document_version", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.Column("source", sa.String(length=40), server_default="website", nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("action IN ('granted','withdrawn')", name="ck_user_consents_action"),
    )
    op.create_index("ix_user_consents_user_id", "user_consents", ["user_id"])
    op.create_index("ix_user_consents_consent_type", "user_consents", ["consent_type"])

def downgrade() -> None:
    op.drop_index("ix_user_consents_consent_type", table_name="user_consents")
    op.drop_index("ix_user_consents_user_id", table_name="user_consents")
    op.drop_table("user_consents")
    op.drop_column("orders", "return_memo_email_sent_at")
    op.drop_column("product_reviews", "public_display_name")
    op.drop_column("product_reviews", "publication_consent")
    op.drop_column("users", "marketing_consent_at")
