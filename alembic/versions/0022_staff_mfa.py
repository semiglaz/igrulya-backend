"""Add mandatory staff MFA credentials and session assurance state."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0022_staff_mfa"
down_revision = "0021_rate_limits_payment_cache"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("staff_accounts", sa.Column("two_factor_secret_encrypted", sa.Text(), nullable=True))
    op.add_column("staff_accounts", sa.Column("two_factor_pending_secret_encrypted", sa.Text(), nullable=True))
    op.add_column("staff_accounts", sa.Column("two_factor_last_used_step", sa.BigInteger(), nullable=True))
    op.add_column(
        "refresh_sessions",
        sa.Column("mfa_verified", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.create_table(
        "staff_mfa_recovery_codes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "staff_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("staff_accounts.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("token_hash", sa.String(length=64), unique=True, nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_staff_mfa_recovery_codes_staff_id", "staff_mfa_recovery_codes", ["staff_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_staff_mfa_recovery_codes_staff_id", table_name="staff_mfa_recovery_codes")
    op.drop_table("staff_mfa_recovery_codes")
    op.drop_column("refresh_sessions", "mfa_verified")
    op.drop_column("staff_accounts", "two_factor_last_used_step")
    op.drop_column("staff_accounts", "two_factor_pending_secret_encrypted")
    op.drop_column("staff_accounts", "two_factor_secret_encrypted")
