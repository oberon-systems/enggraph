"""Every path an HTTP route of a project is served at.

Revision ID: 0017
Revises: 0016
"""

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

TABLES = (
    """
    CREATE TABLE IF NOT EXISTS route_paths (
        project VARCHAR(64) NOT NULL,
        node_id VARCHAR(255) NOT NULL,
        method VARCHAR(16) NOT NULL,
        full_path VARCHAR(1024) NOT NULL,
        mounted BOOLEAN NOT NULL DEFAULT FALSE,
        PRIMARY KEY (project, node_id, method, full_path)
    );
    """,
)

INDEXES: tuple[str, ...] = ()


def upgrade() -> None:
    """Create the table."""
    for statement in (*TABLES, *INDEXES):
        op.execute(statement)


def downgrade() -> None:
    """Drop the table; an index run fills it again."""
    op.execute("DROP TABLE IF EXISTS route_paths;")
