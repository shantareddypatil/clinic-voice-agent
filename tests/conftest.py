"""Every database test runs on SQLite, and on PostgreSQL too when TEST_DATABASE_URL is set.

docker compose up -d
set TEST_DATABASE_URL=postgresql://clinic:clinic@127.0.0.1:5432/clinic_test
"""
import os

import pytest

from app.database import db

POSTGRES = os.getenv("TEST_DATABASE_URL")
TABLES = "appointments, slots, messages, calls"


def _empty_postgres():
    """Make the test database if needed, and drop the tables so every test starts clean."""
    try:
        conn = db.Database(POSTGRES)
    except Exception as err:
        if "does not exist" not in str(err):
            raise
        server, name = POSTGRES.rsplit("/", 1)
        admin = db.Database(f"{server}/postgres")
        admin.execute(f'CREATE DATABASE "{name}"')
        admin.close()
        conn = db.Database(POSTGRES)
    conn.execute(f"DROP TABLE IF EXISTS {TABLES} CASCADE")
    conn.close()


@pytest.fixture(params=[
    "sqlite",
    pytest.param("postgres", marks=pytest.mark.skipif(not POSTGRES, reason="TEST_DATABASE_URL not set")),
])
def database(request, tmp_path):
    """A fresh, empty database: a SQLite file path or a PostgreSQL URL."""
    if request.param == "sqlite":
        return str(tmp_path / "test.db")
    _empty_postgres()
    return POSTGRES
