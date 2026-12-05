"""Add product shipping weight and dimensions."""
from alembic import op
import sqlalchemy as sa

revision = "0013_product_shipping_dims"
down_revision = "0012_reviews_auth_tokens"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.add_column("products", sa.Column("weight_grams", sa.Integer(), nullable=True))
    op.add_column("products", sa.Column("length_cm", sa.Numeric(8, 2), nullable=True))
    op.add_column("products", sa.Column("width_cm", sa.Numeric(8, 2), nullable=True))
    op.add_column("products", sa.Column("height_cm", sa.Numeric(8, 2), nullable=True))
    op.create_check_constraint("ck_products_weight_positive", "products", "weight_grams IS NULL OR weight_grams > 0")
    op.create_check_constraint("ck_products_length_positive", "products", "length_cm IS NULL OR length_cm > 0")
    op.create_check_constraint("ck_products_width_positive", "products", "width_cm IS NULL OR width_cm > 0")
    op.create_check_constraint("ck_products_height_positive", "products", "height_cm IS NULL OR height_cm > 0")


def downgrade() -> None:
    op.drop_constraint("ck_products_height_positive", "products", type_="check")
    op.drop_constraint("ck_products_width_positive", "products", type_="check")
    op.drop_constraint("ck_products_length_positive", "products", type_="check")
    op.drop_constraint("ck_products_weight_positive", "products", type_="check")
    op.drop_column("products", "height_cm")
    op.drop_column("products", "width_cm")
    op.drop_column("products", "length_cm")
    op.drop_column("products", "weight_grams")
