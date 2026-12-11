"""The lock files a parser reads leave the global ignore default.

Revision ID: 0018
Revises: 0017
"""

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

TABLES: tuple[str, ...] = ()

INDEXES: tuple[str, ...] = ()

# Only a line still reading as 0001 wrote it goes; whatever else the document
# holds, edits included, stays.
READ_LOCK_FILES = r"^(Cargo\.lock|poetry\.lock|package-lock\.json)\n"

ROWS = (
    "UPDATE settings SET ignore_patterns = regexp_replace("
    f"ignore_patterns, $re${READ_LOCK_FILES}$re$, '', 'gn')"
    " WHERE project = '_settings' AND ignore_patterns IS NOT NULL;",
)


def upgrade() -> None:
    """Delete the lines of the lock files the lock-file parser reads."""
    for statement in (*TABLES, *INDEXES, *ROWS):
        op.execute(statement)


def downgrade() -> None:
    """Leave the document: it is the user's to edit, and may have been since."""
