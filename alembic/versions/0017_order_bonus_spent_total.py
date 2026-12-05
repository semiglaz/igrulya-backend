"""store bonus amount spent on an order"""
from alembic import op
import sqlalchemy as sa

revision = "0017_order_bonus_spent_total"
down_revision = "0016_telegram_notifications"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("orders", sa.Column("bonus_spent_total", sa.Numeric(12, 2), server_default="0.00", nullable=False))

def downgrade():
    op.drop_column("orders", "bonus_spent_total")
