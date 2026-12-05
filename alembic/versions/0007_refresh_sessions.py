"""Add rotating refresh-token sessions.

The initial bootstrap migration creates current SQLAlchemy metadata. Therefore,
on a fresh database this table may already exist before this revision runs.
Keep this migration safe for both fresh and previously migrated databases.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0007_refresh_sessions"
down_revision = "0006_user_addresses"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "refresh_sessions" not in tables:
        op.create_table(
            "refresh_sessions",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("token_hash", sa.String(length=64), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("replaced_by_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("token_hash", name="uq_refresh_sessions_token_hash"),
        )

    # The bootstrap metadata may have created these indexes already.
    inspector = sa.inspect(bind)
    indexes = {item["name"] for item in inspector.get_indexes("refresh_sessions")}
    constraints = {item["name"] for item in inspector.get_unique_constraints("refresh_sessions")}

    if "uq_refresh_sessions_token_hash" not in constraints and not any(
        item.get("unique") and item.get("column_names") == ["token_hash"]
        for item in inspector.get_indexes("refresh_sessions")
    ):
        op.create_unique_constraint("uq_refresh_sessions_token_hash", "refresh_sessions", ["token_hash"])

    if "ix_refresh_sessions_user_id" not in indexes:
        op.create_index("ix_refresh_sessions_user_id", "refresh_sessions", ["user_id"])
    if "ix_refresh_sessions_expires_at" not in indexes:
        op.create_index("ix_refresh_sessions_expires_at", "refresh_sessions", ["expires_at"])


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "refresh_sessions" not in set(inspector.get_table_names()):
        return

    indexes = {item["name"] for item in inspector.get_indexes("refresh_sessions")}
    if "ix_refresh_sessions_expires_at" in indexes:
        op.drop_index("ix_refresh_sessions_expires_at", table_name="refresh_sessions")
    if "ix_refresh_sessions_user_id" in indexes:
        op.drop_index("ix_refresh_sessions_user_id", table_name="refresh_sessions")
    op.drop_table("refresh_sessions")
