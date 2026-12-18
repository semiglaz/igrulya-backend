"""Redact Telegram bot API URLs from historical delivery errors."""
from alembic import op

revision = "0023_redact_telegram_bot_tokens"
down_revision = "0022_staff_mfa"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE notification_deliveries
        SET last_error = 'Telegram delivery error redacted because it contained a bot API URL'
        WHERE last_error ILIKE '%api.telegram.org/bot%'
        """
    )


def downgrade() -> None:
    # Redaction is intentionally irreversible; the previous values contained credentials.
    pass
