#!/bin/sh
# Runs inside the demo "tests" container. Arguments go to pytest.
set -eu

python - <<'PY'
import asyncio, os, sys
import asyncpg
from sqlalchemy.engine import make_url

url = make_url(os.environ["DATABASE_URL"])

async def main() -> None:
    conn = await asyncpg.connect(user=url.username, password=url.password, host=url.host, port=url.port,
                                 database=url.database, timeout=10)
    try:
        print(f"== Python {sys.version.split()[0]}, PostgreSQL {await conn.fetchval('SHOW server_version')}")
    finally:
        await conn.close()

asyncio.run(main())
PY

echo "== alembic upgrade head (throwaway database of this run)"
alembic upgrade head
alembic current
alembic check  # models and migrations agree

echo "== isolation level of the test database: ${TEST_ISOLATION:-read committed}"
echo "== pytest $*"
exec python -m pytest -p no:cacheprovider "$@"
