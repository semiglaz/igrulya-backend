"""Create a neutral initial loyalty level and attach unassigned accounts."""
from alembic import op
import sqlalchemy as sa
import uuid

revision = "0010_default_loyalty_level"
down_revision = "0009_consent_product_reviews"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    level_id = bind.execute(
        sa.text("SELECT id FROM loyalty_levels WHERE name = :name"),
        {"name": "Начальный"},
    ).scalar()
    if level_id is None:
        level_id = uuid.uuid4()
        bind.execute(
            sa.text("INSERT INTO loyalty_levels (id, name, cashback_percent, min_spend, sort_order, created_at, updated_at) "
                    "VALUES (:id, :name, :percent, :min_spend, :sort_order, now(), now())"),
            {"id": level_id, "name": "Начальный", "percent": 0, "min_spend": 0, "sort_order": 0},
        )
    bind.execute(
        sa.text("UPDATE loyalty_accounts SET level_id = :level_id WHERE level_id IS NULL"),
        {"level_id": level_id},
    )


def downgrade() -> None:
    bind = op.get_bind()
    level_id = bind.execute(
        sa.text("SELECT id FROM loyalty_levels WHERE name = :name"),
        {"name": "Начальный"},
    ).scalar()
    if level_id is not None:
        bind.execute(sa.text("UPDATE loyalty_accounts SET level_id = NULL WHERE level_id = :level_id"), {"level_id": level_id})
        bind.execute(sa.text("DELETE FROM loyalty_levels WHERE id = :level_id"), {"level_id": level_id})
