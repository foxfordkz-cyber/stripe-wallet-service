"""The guard that runs before tests/conftest.py drops and recreates the test database."""

import pytest

from tests.support.safety import UnsafeTestDatabase, check_disposable

LOCAL_TEST = "postgresql+asyncpg://wallet:wallet@127.0.0.1:5432/wallet_test"


@pytest.mark.parametrize(
    "test_url, app_url, allow_host",
    [
        (LOCAL_TEST, None, None),
        ("postgresql+asyncpg://wallet:wallet@localhost/wallet_test", None, None),
        ("postgresql+asyncpg://wallet:wallet@db:5432/wallet_test", None, "db"),
        (LOCAL_TEST, "postgresql+asyncpg://wallet:wallet@127.0.0.1:5432/wallet", None),
    ],
)
def test_accepts_disposable_database(test_url: str, app_url: str | None, allow_host: str | None) -> None:
    assert check_disposable(test_url, app_url=app_url, allow_host=allow_host).database == "wallet_test"


@pytest.mark.parametrize(
    "test_url, app_url, allow_host, reason",
    [
        ("postgresql+asyncpg://wallet:wallet@127.0.0.1:5432/wallet", None, None, "end in '_test'"),
        ("postgresql+asyncpg://wallet:wallet@127.0.0.1:5432/postgres", None, None, "end in '_test'"),
        ("postgresql+asyncpg://wallet:wallet@127.0.0.1:5432/x_test\"; DROP", None, None, "end in '_test'"),
        ("postgresql+asyncpg://wallet:wallet@prod.example.com/wallet_test", None, None, "only local hosts"),
        ("postgresql+asyncpg://wallet:wallet@db/wallet_test", None, "other", "only local hosts"),
        ("sqlite+aiosqlite:///wallet_test", None, None, "PostgreSQL"),
        (LOCAL_TEST, "postgresql+asyncpg://other:pw@127.0.0.1/wallet_test", None, "same database"),
        ("not a url", None, None, "not a valid URL"),
    ],
)
def test_refuses_anything_else(test_url: str, app_url: str | None, allow_host: str | None, reason: str) -> None:
    with pytest.raises(UnsafeTestDatabase, match=reason):
        check_disposable(test_url, app_url=app_url, allow_host=allow_host)
