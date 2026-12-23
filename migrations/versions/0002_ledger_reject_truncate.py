"""Reject TRUNCATE on ledger_entries via the append-only trigger.

The row trigger from 0001 does not fire on TRUNCATE. Both triggers stop a wrong query, not the
table owner (DROP TRIGGER, DISABLE TRIGGER) or a superuser (session_replication_role).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-23
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TRIGGER ledger_entries_append_only_truncate
        BEFORE TRUNCATE ON ledger_entries
        FOR EACH STATEMENT EXECUTE FUNCTION ledger_entries_append_only()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER ledger_entries_append_only_truncate ON ledger_entries")
