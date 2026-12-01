"""Name and id search indexes that hold the project too.

Revision ID: 0012
Revises: 0011
"""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

TABLES: tuple[str, ...] = ()

# btree_gin lets a GIN index hold the project beside the trigrams.
EXTENSIONS = ("CREATE EXTENSION IF NOT EXISTS btree_gin;",)

# Without the project, a search reads the matches of every project.
INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_nodes_project_name_trgm
    ON nodes USING gin (project, name gin_trgm_ops);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_nodes_project_id_trgm
    ON nodes USING gin (project, id gin_trgm_ops);
    """,
)

# Last: dropping an index locks the whole table until the revision commits.
REPLACED = (
    "DROP INDEX IF EXISTS idx_nodes_name_trgm;",
    "DROP INDEX IF EXISTS idx_nodes_id_trgm;",
)


def upgrade() -> None:
    """Create the new indexes, then drop the two they replace."""
    for statement in (*EXTENSIONS, *TABLES, *INDEXES, *REPLACED):
        op.execute(statement)


def downgrade() -> None:
    """Refuse: going back is restoring the backup taken before the upgrade."""
    raise RuntimeError("0012 replaced the name and id indexes: restore a backup")
