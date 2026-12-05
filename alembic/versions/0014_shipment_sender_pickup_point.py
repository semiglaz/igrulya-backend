"""Store carrier handover pickup point separately from recipient destination."""
from alembic import op
import sqlalchemy as sa

revision = "0014_sender_pickup_point"
down_revision = "0013_product_shipping_dims"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "shipments",
        sa.Column("sender_pickup_point_snapshot", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("shipments", "sender_pickup_point_snapshot")
