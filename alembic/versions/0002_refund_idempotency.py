"""Add durable idempotency and provider response to refunds.

The original 0001 bootstrap migration builds metadata dynamically. On a fresh
installation it may already create these columns from the current model, so
this migration checks the live schema before altering it.
"""
from alembic import context, op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0002_refund_idempotency"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

def upgrade():
    if context.is_offline_mode():
        op.execute("""
        DO $migration$
        BEGIN
            IF to_regclass('refunds') IS NOT NULL THEN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'refunds'
                      AND column_name = 'idempotency_key'
                ) THEN
                    ALTER TABLE refunds ADD COLUMN idempotency_key VARCHAR(100);
                    UPDATE refunds
                    SET idempotency_key = gen_random_uuid()::text
                    WHERE idempotency_key IS NULL;
                    ALTER TABLE refunds ALTER COLUMN idempotency_key SET NOT NULL;
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'refunds'
                      AND column_name = 'raw_response'
                ) THEN
                    ALTER TABLE refunds ADD COLUMN raw_response JSON;
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conrelid = to_regclass('refunds')
                      AND contype = 'u'
                      AND conname = 'uq_refunds_idempotency_key'
                ) THEN
                    ALTER TABLE refunds
                    ADD CONSTRAINT uq_refunds_idempotency_key UNIQUE (idempotency_key);
                END IF;
            END IF;
        END
        $migration$;
        """)
        return

    inspector = inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("refunds")}
    if "idempotency_key" not in columns:
        op.add_column("refunds", sa.Column("idempotency_key", sa.String(length=100), nullable=True))
        op.execute("UPDATE refunds SET idempotency_key = gen_random_uuid()::text WHERE idempotency_key IS NULL")
        op.alter_column("refunds", "idempotency_key", nullable=False)
    if "raw_response" not in columns:
        op.add_column("refunds", sa.Column("raw_response", sa.JSON(), nullable=True))

    inspector = inspect(op.get_bind())
    unique_names = {constraint.get("name") for constraint in inspector.get_unique_constraints("refunds")}
    if "uq_refunds_idempotency_key" not in unique_names:
        op.create_unique_constraint("uq_refunds_idempotency_key", "refunds", ["idempotency_key"])

def downgrade():
    if context.is_offline_mode():
        op.execute("""
        DO $migration$
        BEGIN
            IF to_regclass('refunds') IS NOT NULL THEN
                IF EXISTS (
                    SELECT 1 FROM pg_constraint
                    WHERE conrelid = to_regclass('refunds')
                      AND contype = 'u'
                      AND conname = 'uq_refunds_idempotency_key'
                ) THEN
                    ALTER TABLE refunds DROP CONSTRAINT uq_refunds_idempotency_key;
                END IF;
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'refunds'
                      AND column_name = 'raw_response'
                ) THEN
                    ALTER TABLE refunds DROP COLUMN raw_response;
                END IF;
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'refunds'
                      AND column_name = 'idempotency_key'
                ) THEN
                    ALTER TABLE refunds DROP COLUMN idempotency_key;
                END IF;
            END IF;
        END
        $migration$;
        """)
        return

    inspector = inspect(op.get_bind())
    unique_names = {constraint.get("name") for constraint in inspector.get_unique_constraints("refunds")}
    if "uq_refunds_idempotency_key" in unique_names:
        op.drop_constraint("uq_refunds_idempotency_key", "refunds", type_="unique")
    columns = {column["name"] for column in inspect(op.get_bind()).get_columns("refunds")}
    if "raw_response" in columns:
        op.drop_column("refunds", "raw_response")
    if "idempotency_key" in columns:
        op.drop_column("refunds", "idempotency_key")
