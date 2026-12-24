# Decision: the queue of the worker is a table in PostgreSQL

**What is needed.** Find top-ups that Stripe took money for and the wallet did not credit, ask again until Stripe answers, and survive a killed worker. It is a few requests to Stripe per minute, not thousands per second.

**Choice:** `worker_tasks` in the same PostgreSQL, taken with `FOR UPDATE SKIP LOCKED` and a lease. Not Celery or Taskiq with Redis or RabbitMQ.

1. **No message can be lost between two systems.** The `pending` top-up is committed before Stripe is asked, and it is the record of the work. With a broker the service writes to the database and then to the broker. If it dies between the two, nobody looks for that money. The usual repair is an outbox: a table in PostgreSQL and a process that reads it, which is what we have here.
2. **No new way to fail.** If PostgreSQL is away, no money can be credited anyway. A broker that is away would stop the search for lost money while the wallet still works.
3. **A broker does not give "exactly once" either.** By default Celery confirms a task before it runs, so a killed worker loses it. With `acks_late` a task can run twice. Both ways the wallet lock and the unique index have to protect the money, and they do.

**Against it.** We own about 330 lines (`app/services/tasks.py`, `app/worker.py`) for things that Celery has had for years, and there is no ready dashboard like Flower. Idle workers ask the database every 2 seconds. The load of the queue lands on the database with the money. Other services cannot subscribe. It does not show experience with Celery or RabbitMQ.

**When to change it.** When other services need the events, when tasks have nothing to do with this database (emails, reports), or when the queue is a visible part of the database load. Then: an outbox table and RabbitMQ, and the same `reconcile` function behind it.
