"""What each project still owes its queues, written where the graph changes.

Revision ID: 0022
Revises: 0021
"""

from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

TABLES = (
    """
    CREATE TABLE IF NOT EXISTS owed_work (
        project      VARCHAR(64) NOT NULL,
        queue        VARCHAR(16) NOT NULL,
        item         TEXT NOT NULL,
        content_hash VARCHAR(64) NOT NULL DEFAULT '',
        marked_at    TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (project, queue, item)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS owed_work_filled (
        project   VARCHAR(64) NOT NULL,
        queue     VARCHAR(16) NOT NULL,
        version   TEXT NOT NULL,
        filled_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (project, queue)
    );
    """,
)

INDEXES: tuple[str, ...] = ()


def upgrade() -> None:
    """Create the tables, empty: each queue fills its own project by project."""
    for statement in (*TABLES, *INDEXES):
        op.execute(statement)


def downgrade() -> None:
    """Drop the tables."""
    op.execute("DROP TABLE IF EXISTS owed_work_filled;")
    op.execute("DROP TABLE IF EXISTS owed_work;")
