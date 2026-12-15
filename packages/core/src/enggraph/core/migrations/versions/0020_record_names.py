"""The built-in project `_refs` of pointers to outside systems, and their names.

Revision ID: 0020
Revises: 0019
"""

from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

# A reference is a node of `_refs`, keyed like record_links; its names live here
# so (kind, name) finds it whatever the code naming it is called now.
TABLES = (
    """
    CREATE TABLE IF NOT EXISTS record_names (
        record_project VARCHAR(64) NOT NULL,
        record_id VARCHAR(255) NOT NULL,
        kind VARCHAR(32) NOT NULL,
        name VARCHAR(1024) NOT NULL,
        PRIMARY KEY (record_project, record_id, kind, name)
    );
    """,
)

INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS record_names_kind_name
        ON record_names (kind, name);
    """,
)

ROWS = (
    """
    INSERT INTO projects (name, root_path, type)
    VALUES ('_refs', 'refs://agent', 'refs')
    ON CONFLICT (name) DO NOTHING;
    """,
)


def upgrade() -> None:
    """Create the table and add the project row."""
    for statement in (*TABLES, *INDEXES, *ROWS):
        op.execute(statement)


def downgrade() -> None:
    """Refuse: going down would orphan every pointer written."""
    raise RuntimeError("0020 holds the _refs project: restore a backup instead")
