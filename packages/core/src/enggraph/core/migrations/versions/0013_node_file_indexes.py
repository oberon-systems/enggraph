"""Name and path search indexes of the files and directories alone.

Revision ID: 0013
Revises: 0012
"""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

TABLES: tuple[str, ...] = ()

# search_text repeats the condition and the expression, or they are not used.
INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_nodes_file_name_trgm
    ON nodes USING gin (project, name gin_trgm_ops)
    WHERE type IN ('file', 'directory');
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_nodes_file_path_trgm
    ON nodes USING gin (project, (COALESCE(file_path, id)) gin_trgm_ops)
    WHERE type IN ('file', 'directory');
    """,
)


def upgrade() -> None:
    """Create the two indexes."""
    for statement in (*TABLES, *INDEXES):
        op.execute(statement)


def downgrade() -> None:
    """Drop the two indexes: they hold nothing that is not in nodes."""
    op.execute("DROP INDEX IF EXISTS idx_nodes_file_path_trgm;")
    op.execute("DROP INDEX IF EXISTS idx_nodes_file_name_trgm;")
