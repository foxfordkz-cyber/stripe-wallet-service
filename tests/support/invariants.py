"""Independent check of the invariants from docs/architecture.md, section 1, over the whole
database in one REPEATABLE READ snapshot. Each query returns offending rows; all must be empty."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

CHECKS: dict[str, str] = {
    # 1. balance - debt == sum of entries, neither is negative and one is zero; seq numbered 1..last_seq
    "balance minus debt equals SUM(delta_cents)": """
        SELECT w.id, w.balance_cents, w.debt_cents, COALESCE(SUM(e.delta_cents), 0) AS ledger_sum
        FROM wallets w LEFT JOIN ledger_entries e ON e.wallet_id = w.id
        GROUP BY w.id HAVING w.balance_cents <> GREATEST(COALESCE(SUM(e.delta_cents), 0), 0)
                          OR w.debt_cents <> GREATEST(-COALESCE(SUM(e.delta_cents), 0), 0)
    """,
    # Only money taken back by Stripe may push the running sum down below zero: no payment on credit.
    "only a reversal goes below zero": """
        SELECT * FROM (
            SELECT wallet_id, seq, kind, delta_cents,
                   SUM(delta_cents) OVER (PARTITION BY wallet_id ORDER BY seq) AS running
            FROM ledger_entries
        ) r WHERE running < 0 AND delta_cents < 0 AND kind <> 'reversal'
    """,
    "seq is 1..last_seq without gaps": """
        SELECT w.id, w.last_seq, COUNT(e.seq) AS n, COALESCE(MAX(e.seq), 0) AS max_seq, COALESCE(MIN(e.seq), 1) AS min_seq
        FROM wallets w LEFT JOIN ledger_entries e ON e.wallet_id = w.id
        GROUP BY w.id
        HAVING COUNT(e.seq) <> w.last_seq OR COALESCE(MAX(e.seq), 0) <> w.last_seq OR COALESCE(MIN(e.seq), 1) <> 1
    """,
    # 2. succeeded top-up: exactly one credit of its amount; pending/failed: none
    "top-up credits match status": """
        SELECT t.id, t.status, COUNT(e.seq) AS credits, COALESCE(SUM(e.delta_cents), 0) AS credited
        FROM topups t LEFT JOIN ledger_entries e ON e.topup_id = t.id AND e.wallet_id = t.wallet_id AND e.kind = 'topup'
        GROUP BY t.id
        HAVING (t.status = 'succeeded' AND (COUNT(e.seq) <> 1 OR COALESCE(SUM(e.delta_cents), 0) <> t.amount_cents))
            OR (t.status <> 'succeeded' AND COUNT(e.seq) <> 0)
    """,
    "entries belong to their own wallet's top-up / order": """
        SELECT e.wallet_id, e.seq FROM ledger_entries e
        LEFT JOIN topups t ON t.id = e.topup_id
        LEFT JOIN orders o ON o.id = e.order_id
        WHERE (e.topup_id IS NOT NULL AND t.wallet_id <> e.wallet_id)
           OR (e.order_id IS NOT NULL AND o.wallet_id <> e.wallet_id)
    """,
    # 4. refunds and disputes at Stripe: a credited top-up gives back what they ask, at most its amount
    "reversed amount matches the refunds and disputes": """
        SELECT t.id, t.status, t.amount_cents, t.reversed_cents, COALESCE(SUM(r.amount_cents), 0) AS asked,
               COALESCE(SUM(r.taken_cents), 0) AS taken
        FROM topups t LEFT JOIN topup_reversals r ON r.topup_id = t.id AND r.state IN ('pending', 'taken')
        GROUP BY t.id
        HAVING t.reversed_cents <> COALESCE(SUM(r.taken_cents), 0)
            OR t.reversed_cents <> CASE WHEN t.status = 'succeeded'
                                        THEN LEAST(t.amount_cents, COALESCE(SUM(r.amount_cents), 0)) ELSE 0 END
    """,
    "every reversal has taken what the ledger says": """
        SELECT r.id, r.state, r.taken_cents, COALESCE(SUM(e.delta_cents), 0) AS moved
        FROM topup_reversals r LEFT JOIN ledger_entries e ON e.reversal_id = r.id AND e.topup_id = r.topup_id
        GROUP BY r.id HAVING r.taken_cents <> -COALESCE(SUM(e.delta_cents), 0)
    """,
    # 3. order entries follow the transition table; amounts equal the frozen price
    "order entries match status": """
        WITH per_order AS (
            SELECT o.id, o.status, o.amount_cents, o.version,
                   COUNT(*) FILTER (WHERE e.kind = 'debit') AS debits,
                   COUNT(*) FILTER (WHERE e.kind = 'refund') AS refunds,
                   COALESCE(SUM(e.delta_cents) FILTER (WHERE e.kind = 'debit'), 0) AS debit_sum,
                   COALESCE(SUM(e.delta_cents) FILTER (WHERE e.kind = 'refund'), 0) AS refund_sum,
                   MAX(e.seq) FILTER (WHERE e.kind = 'debit') AS debit_seq,
                   MAX(e.seq) FILTER (WHERE e.kind = 'refund') AS refund_seq
            FROM orders o LEFT JOIN ledger_entries e ON e.order_id = o.id AND e.wallet_id = o.wallet_id
            GROUP BY o.id
        )
        SELECT * FROM per_order WHERE NOT (
            (status = 'created'   AND debits = 0 AND refunds = 0 AND version = 1)
         OR (status = 'paid'      AND debits = 1 AND refunds = 0 AND debit_sum = -amount_cents AND version = 2)
         OR (status = 'fulfilled' AND debits = 1 AND refunds = 0 AND debit_sum = -amount_cents AND version = 3)
         OR (status = 'cancelled' AND debits = 1 AND refunds = 1 AND debit_sum = -amount_cents
                                  AND refund_sum = amount_cents AND refund_seq > debit_seq AND version = 3)
        )
    """,
    "stored command results point at the right entry": """
        SELECT c.* FROM order_commands c
        LEFT JOIN ledger_entries e ON e.wallet_id = c.wallet_id AND e.seq = c.effect_seq
        WHERE (c.effect_seq IS NULL AND c.http_status = 200
               AND c.result_code IN ('paid', 'refunded', 'already_paid', 'already_refunded'))
           OR (c.effect_seq IS NOT NULL AND (
                 e.order_id IS DISTINCT FROM c.order_id
              OR (c.action = 'pay' AND e.kind <> 'debit')
              OR (c.action = 'cancel' AND e.kind <> 'refund')))
    """,
}


async def assert_invariants(engine: AsyncEngine) -> None:
    failures: dict[str, list[tuple[object, ...]]] = {}
    async with engine.connect() as conn:
        await conn.execution_options(isolation_level="REPEATABLE READ")
        async with conn.begin():
            await conn.execute(text("SET TRANSACTION READ ONLY"))
            for name, sql in CHECKS.items():
                rows = (await conn.execute(text(sql))).all()
                if rows:
                    failures[name] = [tuple(r) for r in rows[:5]]
    assert not failures, f"invariants violated: {failures}"
