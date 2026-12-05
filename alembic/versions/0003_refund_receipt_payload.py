"""Persist exact item selection sent with partial refund receipt."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0003_refund_receipt_payload"
down_revision = "0002_refund_idempotency"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in inspect(op.get_bind()).get_columns("refunds")}
    if "request_payload" not in columns:
        op.add_column("refunds", sa.Column("request_payload", sa.JSON(), nullable=True))


def downgrade():
    columns = {column["name"] for column in inspect(op.get_bind()).get_columns("refunds")}
    if "request_payload" in columns:
        op.drop_column("refunds", "request_payload")
