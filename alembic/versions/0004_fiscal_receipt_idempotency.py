"""Add idempotency key for YooKassa prepayment offset receipts."""
from alembic import context, op
import sqlalchemy as sa
from sqlalchemy import inspect
revision = "0004_fiscal_receipt_idempotency"
down_revision = "0003_refund_receipt_payload"
branch_labels = None
depends_on = None
def upgrade():
    if context.is_offline_mode():
        op.execute("""
        DO $migration$
        BEGIN
            IF to_regclass('fiscal_receipts') IS NOT NULL THEN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'fiscal_receipts'
                      AND column_name = 'idempotency_key'
                ) THEN
                    ALTER TABLE fiscal_receipts ADD COLUMN idempotency_key VARCHAR(100);
                END IF;
                IF to_regclass('ix_fiscal_receipts_idempotency_key') IS NULL THEN
                    CREATE UNIQUE INDEX ix_fiscal_receipts_idempotency_key
                    ON fiscal_receipts (idempotency_key);
                END IF;
            END IF;
        END
        $migration$;
        """)
        return

    insp=inspect(op.get_bind()); cols={c["name"] for c in insp.get_columns("fiscal_receipts")}
    if "idempotency_key" not in cols: op.add_column("fiscal_receipts",sa.Column("idempotency_key",sa.String(length=100),nullable=True))
    indexes={i["name"] for i in inspect(op.get_bind()).get_indexes("fiscal_receipts")}
    if "ix_fiscal_receipts_idempotency_key" not in indexes: op.create_index("ix_fiscal_receipts_idempotency_key","fiscal_receipts",["idempotency_key"],unique=True)
def downgrade():
    if context.is_offline_mode():
        op.execute("""
        DO $migration$
        BEGIN
            IF to_regclass('ix_fiscal_receipts_idempotency_key') IS NOT NULL THEN
                DROP INDEX ix_fiscal_receipts_idempotency_key;
            END IF;
            IF to_regclass('fiscal_receipts') IS NOT NULL
               AND EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'fiscal_receipts'
                      AND column_name = 'idempotency_key'
               ) THEN
                ALTER TABLE fiscal_receipts DROP COLUMN idempotency_key;
            END IF;
        END
        $migration$;
        """)
        return

    indexes={i["name"] for i in inspect(op.get_bind()).get_indexes("fiscal_receipts")}
    if "ix_fiscal_receipts_idempotency_key" in indexes: op.drop_index("ix_fiscal_receipts_idempotency_key",table_name="fiscal_receipts")
    cols={c["name"] for c in inspect(op.get_bind()).get_columns("fiscal_receipts")}
    if "idempotency_key" in cols: op.drop_column("fiscal_receipts","idempotency_key")
