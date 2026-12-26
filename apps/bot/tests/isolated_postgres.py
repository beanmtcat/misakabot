"""Give a test its own PostgreSQL schema, never the tables of the connected database."""

from __future__ import annotations

import os
import unittest
import uuid
from urllib.parse import quote

from misakabot.repository import PostgresAuditRepository

URL_VARIABLE = "MISAKABOT_TEST_POSTGRES_URL"
requires_postgres = unittest.skipUnless(os.environ.get(URL_VARIABLE), f"{URL_VARIABLE} is not configured")


def isolated_repository(case: unittest.TestCase) -> PostgresAuditRepository:
    """Every connection of the returned repository resolves names only in a fresh schema."""
    import psycopg

    url = os.environ[URL_VARIABLE]
    schema = f"misakabot_test_{uuid.uuid4().hex}"
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')

    def drop() -> None:
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')

    case.addCleanup(drop)
    separator = "&" if "?" in url else "?"
    # Only this schema is on the path: a missing table fails instead of falling back to public.
    repository = PostgresAuditRepository(f"{url}{separator}options={quote(f'-csearch_path={schema}')}")
    row = repository.query_one("SELECT current_schema() AS name, current_setting('search_path') AS path")
    if row != {"name": schema, "path": schema}:
        raise RuntimeError(f"PostgreSQL test isolation failed: {row}")
    return repository
