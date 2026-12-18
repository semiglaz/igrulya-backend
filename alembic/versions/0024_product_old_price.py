"""Add product old price for discounts."""
from alembic import op
import sqlalchemy as sa

revision = "0024_product_old_price"
down_revision = "0023_redact_telegram_bot_tokens"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.add_column("products", sa.Column("old_price", sa.Numeric(12, 2), nullable=True))
    op.create_check_constraint(
        "ck_products_old_price_gt_retail_price",
        "products",
        "old_price IS NULL OR (old_price > 0 AND old_price > retail_price)",
    )

def downgrade() -> None:
    op.drop_constraint("ck_products_old_price_gt_retail_price", "products", type_="check")
    op.drop_column("products", "old_price")
