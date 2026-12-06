"""The revision of the code that last recorded what a project provides and takes.

Revision ID: 0016
Revises: 0015
"""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

# A run where nothing moved skips the links between projects, so a fix to
# their readers reached no unchanged tree without this.
TABLES = (
    """
    CREATE TABLE IF NOT EXISTS project_link_revisions (
        project VARCHAR(64) NOT NULL,
        revision VARCHAR(16) NOT NULL,
        updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (project)
    );
    """,
)

INDEXES: tuple[str, ...] = ()


def upgrade() -> None:
    """Create the table."""
    for statement in (*TABLES, *INDEXES):
        op.execute(statement)


def downgrade() -> None:
    """Drop the table: the next run records every project's links again."""
    op.execute("DROP TABLE IF EXISTS project_link_revisions;")
