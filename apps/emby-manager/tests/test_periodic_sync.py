import asyncio
import unittest
from unittest.mock import AsyncMock

import psycopg
from fastapi import HTTPException

from emby_manager.api import _periodic_sync, _remote_operation


class PeriodicSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_database_failure_does_not_stop_future_runs(self) -> None:
        stop = asyncio.Event()

        async def sync():
            if operation.await_count == 1:
                raise psycopg.OperationalError("temporary DNS failure")
            stop.set()
            return {"updated": 1}

        operation = AsyncMock(side_effect=sync)
        with self.assertLogs("emby_manager.api", level="ERROR"):
            await asyncio.wait_for(_periodic_sync("series", 0, operation, stop), timeout=2)
        self.assertEqual(operation.await_count, 2)

    async def test_remote_operation_converts_database_failure_to_bad_gateway(self) -> None:
        async def failing_sync():
            raise psycopg.OperationalError("temporary DNS failure")

        with self.assertLogs("emby_manager.api", level="ERROR"), self.assertRaises(HTTPException) as caught:
            await _remote_operation(failing_sync())
        self.assertEqual(caught.exception.status_code, 502)
