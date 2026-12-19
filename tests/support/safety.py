"""Guard run by tests/conftest.py before it drops and recreates the test database.

The fixture executes `DROP DATABASE ... WITH (FORCE)`, so a wrong TEST_DATABASE_URL could destroy
real data. It runs only against a database that is clearly disposable:

- PostgreSQL, database name made of [A-Za-z0-9_] and ending in `_test`;
- a local host (127.0.0.1, localhost, ::1 or a Unix socket), or exactly the host named in
  TEST_DATABASE_ALLOW_HOST (the throwaway Compose stack sets it to `db`);
- not the database the application itself uses (DATABASE_URL).
"""

import re

from sqlalchemy.engine import URL, make_url

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DISPOSABLE_NAME = re.compile(r"[A-Za-z0-9_]+_test")


class UnsafeTestDatabase(RuntimeError):
    pass


def _address(url: URL) -> tuple[str, int, str]:
    return (url.host or "", url.port or 5432, url.database or "")


def check_disposable(test_url: str, *, app_url: str | None = None, allow_host: str | None = None) -> URL:
    """Return the parsed URL if it is safe to drop and recreate; raise UnsafeTestDatabase otherwise."""
    try:
        url = make_url(test_url)
    except Exception as exc:  # noqa: BLE001
        raise UnsafeTestDatabase(f"TEST_DATABASE_URL is not a valid URL: {exc}") from None
    if url.get_backend_name() != "postgresql":
        raise UnsafeTestDatabase(f"TEST_DATABASE_URL must point to PostgreSQL, got {url.get_backend_name()!r}")
    if not DISPOSABLE_NAME.fullmatch(url.database or ""):
        raise UnsafeTestDatabase(
            f"refusing to drop database {url.database!r}: the name must consist of [A-Za-z0-9_] and end in '_test'"
        )
    if url.host and url.host not in LOCAL_HOSTS and url.host != allow_host:
        raise UnsafeTestDatabase(
            f"refusing to drop a database on host {url.host!r}: only local hosts are allowed; "
            "set TEST_DATABASE_ALLOW_HOST to that exact host if it is a throwaway server"
        )
    if app_url:
        try:
            app = make_url(app_url)
        except Exception:  # noqa: BLE001
            app = None
        if app is not None and _address(app) == _address(url):
            raise UnsafeTestDatabase("TEST_DATABASE_URL points to the same database as DATABASE_URL")
    return url
