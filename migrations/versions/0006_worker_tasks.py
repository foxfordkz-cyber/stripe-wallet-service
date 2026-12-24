"""The queue of the worker: worker_tasks.

A new table that nothing else refers to, so the version before this one runs next to it. The worker fills it
from `topups` and from Stripe, so a downgrade loses no money, only the list of tasks that were given up.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "worker_tasks",
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("topup_id", UUID(as_uuid=True), nullable=True),
        sa.Column("run_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("attempts", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("lease", UUID(as_uuid=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("gave_up_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("key", name="pk_worker_tasks"),
        sa.CheckConstraint(
            "kind IN ('sweep_pending', 'sweep_reversals', 'topup_pending', 'topup_reversal')",
            name=op.f("ck_worker_tasks_kind"),
        ),
        sa.CheckConstraint(
            "(topup_id IS NULL) = (kind IN ('sweep_pending', 'sweep_reversals'))", name=op.f("ck_worker_tasks_topup")
        ),
        sa.CheckConstraint("gave_up_at IS NULL OR topup_id IS NOT NULL", name=op.f("ck_worker_tasks_sweeps_go_on")),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_worker_tasks_attempts_non_negative")),
    )
    op.create_index(
        "ix_worker_tasks_due", "worker_tasks", ["run_at"], postgresql_where=sa.text("gave_up_at IS NULL")
    )


def downgrade() -> None:
    op.drop_table("worker_tasks")
