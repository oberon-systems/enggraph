"""Networks and addresses each project declares, mentions or lists.

Revision ID: 0015
Revises: 0014
"""

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

TABLES = (
    """
    CREATE TABLE IF NOT EXISTS network_names (
        project VARCHAR(64) NOT NULL,
        cidr CIDR NOT NULL,
        source_id VARCHAR(255) NOT NULL,
        role VARCHAR(16) NOT NULL,
        PRIMARY KEY (project, cidr, source_id, role),
        CONSTRAINT network_names_role CHECK (role IN ('declares', 'mentions', 'lists'))
    );
    """,
)

INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_network_names_cidr
    ON network_names USING gist (cidr inet_ops);
    """,
)


def upgrade() -> None:
    """Create the table and its containment index."""
    for statement in (*TABLES, *INDEXES):
        op.execute(statement)


def downgrade() -> None:
    """Drop the table; an index run fills it again."""
    op.execute("DROP TABLE IF EXISTS network_names;")
