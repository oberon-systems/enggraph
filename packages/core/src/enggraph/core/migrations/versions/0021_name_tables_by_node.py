"""Indexes reading the name tables by node, for the pointers a node's names reach.

Revision ID: 0021
Revises: 0020
"""

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

TABLES = ()

INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_provided_names_node
        ON provided_names (project, node_id);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_taken_names_source
        ON taken_names (project, source_id);
    """,
)


def upgrade() -> None:
    """Create the indexes."""
    for statement in (*TABLES, *INDEXES):
        op.execute(statement)


def downgrade() -> None:
    """Drop the indexes."""
    op.execute("DROP INDEX IF EXISTS idx_taken_names_source;")
    op.execute("DROP INDEX IF EXISTS idx_provided_names_node;")
