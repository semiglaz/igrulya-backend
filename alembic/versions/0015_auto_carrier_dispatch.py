"""Persist automatic carrier-dispatch state for paid orders."""
from alembic import op
import sqlalchemy as sa

revision = "0015_auto_carrier_dispatch"
down_revision = "0014_sender_pickup_point"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("shipments", sa.Column("auto_dispatch_status", sa.String(length=32), server_default="manual", nullable=False))
    op.add_column("shipments", sa.Column("auto_dispatch_attempts", sa.Integer(), server_default="0", nullable=False))
    op.add_column("shipments", sa.Column("auto_dispatch_error", sa.Text(), nullable=True))
    op.add_column("shipments", sa.Column("auto_dispatch_updated_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("shipments", "auto_dispatch_updated_at")
    op.drop_column("shipments", "auto_dispatch_error")
    op.drop_column("shipments", "auto_dispatch_attempts")
    op.drop_column("shipments", "auto_dispatch_status")
