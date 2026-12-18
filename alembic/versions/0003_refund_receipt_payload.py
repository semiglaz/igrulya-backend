"""Persist exact item selection sent with partial refund receipt."""
from alembic import context, op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0003_refund_receipt_payload"
down_revision = "0002_refund_idempotency"
branch_labels = None
depends_on = None


def upgrade():
    if context.is_offline_mode():
        op.execute("""
        DO $migration$
        BEGIN
            IF to_regclass('refunds') IS NOT NULL
               AND NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'refunds'
                      AND column_name = 'request_payload'
               ) THEN
                ALTER TABLE refunds ADD COLUMN request_payload JSON;
            END IF;
        END
        $migration$;
        """)
        return

    columns = {column["name"] for column in inspect(op.get_bind()).get_columns("refunds")}
    if "request_payload" not in columns:
        op.add_column("refunds", sa.Column("request_payload", sa.JSON(), nullable=True))


def downgrade():
    if context.is_offline_mode():
        op.execute("""
        DO $migration$
        BEGIN
            IF to_regclass('refunds') IS NOT NULL
               AND EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'refunds'
                      AND column_name = 'request_payload'
               ) THEN
                ALTER TABLE refunds DROP COLUMN request_payload;
            END IF;
        END
        $migration$;
        """)
        return

    columns = {column["name"] for column in inspect(op.get_bind()).get_columns("refunds")}
    if "request_payload" in columns:
        op.drop_column("refunds", "request_payload")
