"""Add per-user access-token version for immediate password-reset revocation."""
from alembic import op
import sqlalchemy as sa

revision = "0019_auth_token_version"
down_revision = "0018_legal_consents_reviews"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("auth_token_version", sa.Integer(), server_default="1", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("users", "auth_token_version")
