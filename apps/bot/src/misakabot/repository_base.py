"""Connections and transactions, shared by the parts of the repository."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Generator
from contextlib import closing, contextmanager
from typing import LiteralString

from .database import DatabaseConnection


class RepositoryBase(ABC):
    @abstractmethod
    def _connect(self) -> DatabaseConnection: ...

    @abstractmethod
    def _lock_for_write(self, connection: DatabaseConnection, lock_key: int) -> None: ...

    @contextmanager
    def write_transaction(self, lock_key: int) -> Generator[DatabaseConnection]:
        """Run one short transaction, serialised against others using the same key."""
        with closing(self._connect()) as connection:
            self._lock_for_write(connection, lock_key)
            try:
                yield connection
            except BaseException:
                connection.rollback()
                raise
            connection.commit()

    def query_all(self, sql: LiteralString, parameters: tuple[object, ...] | list[object] = ()) -> list[dict[str, object]]:
        """Execute a read query and return portable mapping rows for the audit API."""
        with closing(self._connect()) as connection:
            cursor = connection.execute(sql, parameters)
            columns = cursor.columns
            return [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    def query_one(
        self, sql: LiteralString, parameters: tuple[object, ...] | list[object] = ()
    ) -> dict[str, object] | None:
        with closing(self._connect()) as connection:
            cursor = connection.execute(sql, parameters)
            row = cursor.fetchone()
            if row is None:
                return None
            columns = cursor.columns
            return dict(zip(columns, row, strict=True))

    def execute_write(self, sql: LiteralString, parameters: tuple[object, ...] | list[object] = ()) -> int:
        with closing(self._connect()) as connection:
            cursor = connection.execute(sql, parameters)
            connection.commit()
            return int(cursor.rowcount)
