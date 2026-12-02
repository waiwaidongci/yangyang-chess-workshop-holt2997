"""Shared fixtures for the split-handoff tests.

Set ``SPLIT_TEST_DATABASE_URL`` to a throwaway PostgreSQL database.  Its public
schema is dropped and rebuilt, so never point it at real data.  Redis is
replaced with an in-memory stand-in so the quota and wake-up paths work.
"""
import os

import pytest

TEST_URL = os.getenv("SPLIT_TEST_DATABASE_URL")

# Configuration is read once, when ``src.config`` is first imported.  Point it at
# the throwaway test database before anything touches ``src``.
if TEST_URL:
    os.environ["DATABASE_URL"] = TEST_URL
os.environ.setdefault("JWT_SECRET", "t" * 40)
os.environ.setdefault("SEED_DEMO", "false")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")

requires_db = pytest.mark.skipif(not TEST_URL, reason="Set SPLIT_TEST_DATABASE_URL to run.")


def _install_fake_redis():
    try:
        import fakeredis
    except Exception:
        return False
    try:
        import src.cache as cache

        cache.client = fakeredis.FakeRedis(decode_responses=False)
        return True
    except Exception:
        return False


_fake_redis_ready = _install_fake_redis()


@pytest.fixture(scope="session")
def database():
    if not TEST_URL:
        pytest.skip("SPLIT_TEST_DATABASE_URL is not set.")

    import psycopg

    with psycopg.connect(TEST_URL, autocommit=True) as raw:
        raw.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")

    import src.cache as cache
    cache.write_allowed = lambda *args, **kwargs: True
    import src.routes.auth as auth_route
    auth_route.write_allowed = cache.write_allowed

    from src.database import migrate, pool
    from src.enums import Role
    from src.models import users
    from src.security import password_digest

    pool.open(wait=True)
    migrate()
    with pool.connection() as conn:
        for role in Role:
            users.insert(conn, role.value, role.value, password_digest("Local-chess-2026!"))
    yield pool
    pool.close()


@pytest.fixture(scope="session")
def client(database):
    from fastapi.testclient import TestClient

    from src.app import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def _clean_split_tables(request):
    """Each storage test starts and ends with no split plans or receipts."""
    if "database" not in request.fixturenames and "client" not in request.fixturenames:
        yield
        return
    if not TEST_URL:
        yield
        return
    from src.database import pool

    def wipe():
        with pool.connection() as conn:
            conn.execute("DELETE FROM split_signoffs")
            conn.execute("DELETE FROM split_plans")

    wipe()
    yield
    wipe()
