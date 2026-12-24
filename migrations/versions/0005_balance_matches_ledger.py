"""PostgreSQL refuses a balance that the ledger does not explain, and an entry that no balance includes.

Until now only the code kept `balance_cents - debt_cents` equal to the sum of the entries. A wrong UPDATE of
a wallet made or lost money without a trace.

Both triggers run at the commit, so the order of the statements in a transaction does not matter. The check
of a wallet reads only the entries that its update has added, not the whole history: if the balance was right
before, it is right after. A difference that is older than this migration is not found by it; the query in
docs/operations.md finds it.

The triggers stop a wrong query, not the table owner, like those of 0001 and 0002.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-24
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION wallet_matches_ledger() RETURNS trigger
        LANGUAGE plpgsql AS $$
        DECLARE
            old_seq bigint := 0;
            old_total bigint := 0;
            entries bigint;
            moved numeric;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                old_seq := OLD.last_seq;
                old_total := OLD.balance_cents - OLD.debt_cents;
            END IF;
            SELECT count(*), coalesce(sum(delta_cents), 0) INTO entries, moved
            FROM ledger_entries
            WHERE wallet_id = NEW.id AND seq > old_seq AND seq <= NEW.last_seq;
            IF entries <> NEW.last_seq - old_seq
                OR moved <> NEW.balance_cents - NEW.debt_cents - old_total THEN
                RAISE EXCEPTION 'wallet % does not match its ledger: % cents and % numbers, but entries of % cents and % numbers',
                    NEW.id, NEW.balance_cents - NEW.debt_cents - old_total, NEW.last_seq - old_seq, moved, entries
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER wallet_matches_ledger
        AFTER INSERT OR UPDATE ON wallets
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION wallet_matches_ledger()
        """
    )
    op.execute(
        """
        CREATE FUNCTION ledger_entry_is_in_balance() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM wallets WHERE id = NEW.wallet_id AND last_seq >= NEW.seq) THEN
                RAISE EXCEPTION 'entry % of wallet % is not in its balance', NEW.seq, NEW.wallet_id
                    USING ERRCODE = 'check_violation';
            END IF;
            RETURN NULL;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER ledger_entry_is_in_balance
        AFTER INSERT ON ledger_entries
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION ledger_entry_is_in_balance()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER ledger_entry_is_in_balance ON ledger_entries")
    op.execute("DROP FUNCTION ledger_entry_is_in_balance()")
    op.execute("DROP TRIGGER wallet_matches_ledger ON wallets")
    op.execute("DROP FUNCTION wallet_matches_ledger()")
