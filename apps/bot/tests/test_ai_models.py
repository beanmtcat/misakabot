from __future__ import annotations

import asyncio
import os
import unittest
from collections.abc import Awaitable, Callable, Mapping
from typing import cast
from unittest.mock import patch

import httpx2
from httpcore2._async.http_proxy import AsyncHTTPProxy

from misakabot.ai_models import build_httpx2_client


async def _start_fake_proxy(
    handler: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
) -> tuple[asyncio.Server, str]:
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    sock = server.sockets[0]
    host, port = cast(tuple[str, int], sock.getsockname()[:2])
    return server, f"http://{host}:{port}"


async def _read_connect_headers(reader: asyncio.StreamReader) -> None:
    while True:
        line = await reader.readline()
        if not line or line in (b"\r\n", b"\n"):
            return


def _proxy_pools(client: httpx2.AsyncClient) -> list[AsyncHTTPProxy]:
    transports: list[object] = [getattr(client, "_transport", None)]
    mounts_obj: object = getattr(client, "_mounts", None)
    if isinstance(mounts_obj, Mapping):
        mounts = cast(Mapping[object, object], mounts_obj)
        transports.extend(mounts.values())
    pools: list[AsyncHTTPProxy] = []
    for transport in transports:
        pool = getattr(transport, "_pool", None)
        if isinstance(pool, AsyncHTTPProxy):
            pools.append(pool)
    return pools


class SafeProxyAsyncClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_tls_after_connect_200_releases_pool_slots(self) -> None:
        async def eof_after_connect(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                await _read_connect_headers(reader)
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server, proxy_url = await _start_fake_proxy(eof_after_connect)
        try:
            async with build_httpx2_client(
                proxy=proxy_url,
                trust_env=False,
                limits=httpx2.Limits(max_connections=2, max_keepalive_connections=2),
                timeout=httpx2.Timeout(2.0, pool=0.5),
            ) as client:
                for _ in range(5):
                    with self.assertRaises(httpx2.ConnectError):
                        _ = await client.get("https://example.invalid/test")

                pools = _proxy_pools(client)
                self.assertEqual(len(pools), 1)
                self.assertEqual(len(pools[0].connections), 0)
        finally:
            server.close()
            await server.wait_closed()

    async def test_cancelled_tls_handshake_after_connect_200_releases_pool_slots(self) -> None:
        release = asyncio.Event()

        async def hang_after_connect(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                await _read_connect_headers(reader)
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
                _ = await release.wait()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        server, proxy_url = await _start_fake_proxy(hang_after_connect)
        try:
            async with build_httpx2_client(
                proxy=proxy_url,
                trust_env=False,
                limits=httpx2.Limits(max_connections=2, max_keepalive_connections=2),
                timeout=httpx2.Timeout(5.0, pool=0.3),
            ) as client:
                for _ in range(4):
                    with self.assertRaises(TimeoutError):
                        async with asyncio.timeout(0.15):
                            _ = await client.get("https://example.invalid/test")

                pools = _proxy_pools(client)
                self.assertEqual(len(pools), 1)
                self.assertEqual(len(pools[0].connections), 0)
        finally:
            release.set()
            server.close()
            await server.wait_closed()

    async def test_env_proxy_client_releases_pool_slots(self) -> None:
        async def eof_after_connect(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                await _read_connect_headers(reader)
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server, proxy_url = await _start_fake_proxy(eof_after_connect)
        try:
            with patch.dict(
                os.environ,
                {"HTTPS_PROXY": proxy_url, "HTTP_PROXY": proxy_url, "NO_PROXY": ""},
                clear=False,
            ):
                async with build_httpx2_client(timeout=2.0) as client:
                    for _ in range(3):
                        with self.assertRaises(httpx2.ConnectError):
                            _ = await client.get("https://example.invalid/test")

                    pools = _proxy_pools(client)
                    self.assertGreaterEqual(len(pools), 1)
                    for pool in pools:
                        self.assertEqual(len(pool.connections), 0)
        finally:
            server.close()
            await server.wait_closed()
