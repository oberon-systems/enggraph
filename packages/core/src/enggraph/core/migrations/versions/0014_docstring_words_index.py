"""Words index of the docstring chunks alone.

Revision ID: 0014
Revises: 0013
"""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

TABLES: tuple[str, ...] = ()

# The search repeats the condition, or the index is not used.
INDEXES = (
    """
    CREATE INDEX IF NOT EXISTS idx_chunks_docstring_words
    ON chunks USING gin (words)
    WHERE kind = 'docstring';
    """,
)


def upgrade() -> None:
    """Create the index."""
    for statement in (*TABLES, *INDEXES):
        op.execute(statement)


def downgrade() -> None:
    """Drop the index: it holds nothing that is not in chunks."""
    op.execute("DROP INDEX IF EXISTS idx_chunks_docstring_words;")
