"""Create customer saved addresses table (model existed but migration was missing)."""
from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0006_user_addresses"
down_revision = "0005_shipment_events"
branch_labels = None
depends_on = None


def upgrade():
    if context.is_offline_mode():
        op.execute("""
        DO $migration$
        BEGIN
            IF to_regclass('user_addresses') IS NULL THEN
                CREATE TABLE user_addresses (
                    id UUID NOT NULL PRIMARY KEY,
                    user_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                    title VARCHAR(100) NOT NULL,
                    recipient_name VARCHAR(200) NOT NULL,
                    phone VARCHAR(32) NOT NULL,
                    country VARCHAR(2) DEFAULT 'RU' NOT NULL,
                    region VARCHAR(120),
                    city VARCHAR(120) NOT NULL,
                    postal_code VARCHAR(20),
                    address_line VARCHAR(500) NOT NULL,
                    is_default BOOLEAN DEFAULT FALSE NOT NULL,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
                    updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL
                );
            END IF;
            IF to_regclass('ix_user_addresses_user_id') IS NULL THEN
                CREATE INDEX ix_user_addresses_user_id ON user_addresses (user_id);
            END IF;
            WITH ranked AS (
                SELECT id,
                       ROW_NUMBER() OVER (
                           PARTITION BY user_id
                           ORDER BY updated_at DESC, created_at DESC
                       ) AS rn
                FROM user_addresses
                WHERE is_default = TRUE
            )
            UPDATE user_addresses
            SET is_default = FALSE
            WHERE id IN (SELECT id FROM ranked WHERE rn > 1);
            IF to_regclass('uq_user_addresses_one_default_per_user') IS NULL THEN
                CREATE UNIQUE INDEX uq_user_addresses_one_default_per_user
                ON user_addresses (user_id)
                WHERE is_default = TRUE;
            END IF;
        END
        $migration$;
        """)
        return

    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "user_addresses" not in inspector.get_table_names():
        op.create_table(
            "user_addresses",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("title", sa.String(length=100), nullable=False),
            sa.Column("recipient_name", sa.String(length=200), nullable=False),
            sa.Column("phone", sa.String(length=32), nullable=False),
            sa.Column("country", sa.String(length=2), nullable=False, server_default="RU"),
            sa.Column("region", sa.String(length=120), nullable=True),
            sa.Column("city", sa.String(length=120), nullable=False),
            sa.Column("postal_code", sa.String(length=20), nullable=True),
            sa.Column("address_line", sa.String(length=500), nullable=False),
            sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_user_addresses_user_id", "user_addresses", ["user_id"])
    # Keep at most one default address per customer, including on legacy databases.
    op.execute("""WITH ranked AS (SELECT id, ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY updated_at DESC, created_at DESC) AS rn FROM user_addresses WHERE is_default = TRUE) UPDATE user_addresses SET is_default = FALSE WHERE id IN (SELECT id FROM ranked WHERE rn > 1)""")
    indexes = {item["name"] for item in sa.inspect(bind).get_indexes("user_addresses")}
    if "uq_user_addresses_one_default_per_user" not in indexes:
        op.create_index("uq_user_addresses_one_default_per_user", "user_addresses", ["user_id"], unique=True, postgresql_where=sa.text("is_default = true"))


def downgrade():
    if context.is_offline_mode():
        op.execute("""
        DO $migration$
        BEGIN
            IF to_regclass('user_addresses') IS NOT NULL THEN
                IF to_regclass('uq_user_addresses_one_default_per_user') IS NOT NULL THEN
                    DROP INDEX uq_user_addresses_one_default_per_user;
                END IF;
                DROP TABLE user_addresses;
            END IF;
        END
        $migration$;
        """)
        return

    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "user_addresses" not in inspector.get_table_names():
        return

    # Remove the partial unique index before dropping the table. The regular
    # user_id index is dropped automatically with the table by PostgreSQL.
    indexes = {item["name"] for item in inspector.get_indexes("user_addresses")}
    if "uq_user_addresses_one_default_per_user" in indexes:
        op.drop_index(
            "uq_user_addresses_one_default_per_user",
            table_name="user_addresses",
        )
    op.drop_table("user_addresses")
