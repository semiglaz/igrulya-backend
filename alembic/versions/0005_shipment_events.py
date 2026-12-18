
"""Create append-only shipment event ledger."""

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy import inspect

revision = "0005_shipment_events"
down_revision = "0004_fiscal_receipt_idempotency"
branch_labels = None
depends_on = None


def upgrade():
    if context.is_offline_mode():
        op.execute("""
        DO $migration$
        BEGIN
            IF to_regclass('shipment_events') IS NULL THEN
                CREATE TABLE shipment_events (
                    id UUID NOT NULL PRIMARY KEY,
                    shipment_id UUID NOT NULL REFERENCES shipments(id) ON DELETE RESTRICT,
                    provider_event_id VARCHAR(180),
                    provider_status VARCHAR(100),
                    normalized_status VARCHAR(40) NOT NULL,
                    description TEXT,
                    location VARCHAR(250),
                    event_time TIMESTAMP WITH TIME ZONE,
                    payload JSON,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
                    CONSTRAINT uq_shipment_events_provider_event_id UNIQUE (provider_event_id)
                );
            END IF;
            IF to_regclass('shipment_events') IS NOT NULL
               AND to_regclass('ix_shipment_events_shipment_id') IS NULL THEN
                CREATE INDEX ix_shipment_events_shipment_id
                ON shipment_events (shipment_id);
            END IF;
        END
        $migration$;
        """)
        return

    bind = op.get_bind()
    inspector = inspect(bind)

    # Создаём таблицу, только если её ещё нет.
    tables = set(inspector.get_table_names())

    if "shipment_events" not in tables:
        op.create_table(
            "shipment_events",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "shipment_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("shipments.id", ondelete="RESTRICT"),
                nullable=False,
            ),
            sa.Column("provider_event_id", sa.String(180), nullable=True),
            sa.Column("provider_status", sa.String(100), nullable=True),
            sa.Column("normalized_status", sa.String(40), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("location", sa.String(250), nullable=True),
            sa.Column("event_time", sa.DateTime(timezone=True), nullable=True),
            sa.Column("payload", sa.JSON(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.UniqueConstraint(
                "provider_event_id",
                name="uq_shipment_events_provider_event_id",
            ),
        )

    # Проверяем индекс отдельно: он тоже мог быть создан в 0001.
    inspector = inspect(bind)
    indexes = {
        index["name"]
        for index in inspector.get_indexes("shipment_events")
    }

    if "ix_shipment_events_shipment_id" not in indexes:
        op.create_index(
            "ix_shipment_events_shipment_id",
            "shipment_events",
            ["shipment_id"],
        )


def downgrade():
    if context.is_offline_mode():
        op.execute("DROP TABLE IF EXISTS shipment_events")
        return

    bind = op.get_bind()
    inspector = inspect(bind)

    tables = set(inspector.get_table_names())

    if "shipment_events" not in tables:
        return

    indexes = {
        index["name"]
        for index in inspector.get_indexes("shipment_events")
    }

    if "ix_shipment_events_shipment_id" in indexes:
        op.drop_index(
            "ix_shipment_events_shipment_id",
            table_name="shipment_events",
        )

    op.drop_table("shipment_events")
