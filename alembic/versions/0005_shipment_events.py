
"""Create append-only shipment event ledger."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy import inspect

revision = "0005_shipment_events"
down_revision = "0004_fiscal_receipt_idempotency"
branch_labels = None
depends_on = None


def upgrade():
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
