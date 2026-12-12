"""The newest commit of each node, as its host agent's git last read it.

Revision ID: 0019
Revises: 0018
"""

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

TABLES = (
    """
    CREATE TABLE IF NOT EXISTS node_git_links (
        project VARCHAR(64) NOT NULL,
        node_id VARCHAR(255) NOT NULL,
        state VARCHAR(16) NOT NULL,
        hash VARCHAR(40),
        file_hash VARCHAR(32) NOT NULL,
        head VARCHAR(40),
        checked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (project, node_id),
        CONSTRAINT node_git_links_state
            CHECK (state IN ('committed', 'uncommitted', 'untracked', 'failed'))
    );
    """,
)

INDEXES: tuple[str, ...] = ()


def upgrade() -> None:
    """Create the table: it starts empty and fills as nodes are looked up."""
    for statement in (*TABLES, *INDEXES):
        op.execute(statement)


def downgrade() -> None:
    """Drop the table; lookups fill it again."""
    op.execute("DROP TABLE IF EXISTS node_git_links;")
