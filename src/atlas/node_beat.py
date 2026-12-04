"""NODE-HEARTBEAT-1: the node's calls to the orchestrator never hang on a dead connection.

On 2026-12-04 a reset of the production server left the 18 browser nodes without heartbeats:
each heartbeat waited, with no limit of its own, on a pooled connection that had died with the
old boot, so the manager marked every browser node offline, while their work polls and uploads
went on. Now:

- every short call (register, the work poll, progress, a failed run) ends after CALL_SECONDS,
  the heartbeat after HEARTBEAT_SECONDS (NodeSettings.heartbeat_timeout); the limit covers the
  whole call, from the wait for a pooled connection to the last byte of the reply. An upload
  keeps its own timeouts (node_upload.timeout): a census is imported before the reply;
- the heartbeat goes on its own one-connection session (Beat), closed and opened again after a
  failed beat, so the next one starts on a fresh connection, never on another pooled one that
  died at the same moment;
- every connection the node opens has TCP keepalive on (keepalive_socket): a connection waiting
  on a long reply (an upload's import) to a server that went away fails within about
  KEEP_IDLE + KEEP_INTERVAL * KEEP_COUNT seconds instead of the read timeout.

A failed call closes its own connection (aiohttp does not pool a connection whose request or
reply did not end), so the next call opens a new one.
"""

from __future__ import annotations

import socket
import ssl
from typing import Any

import aiohttp

CALL_SECONDS = 30.0
HEARTBEAT_SECONDS = 10.0
KEEP_IDLE, KEEP_INTERVAL, KEEP_COUNT = 15, 5, 3

# The keepalive options, by their Linux and macOS names (TCP_KEEPALIVE is macOS's idle time).
_TCP_KEEP = (
    ("TCP_KEEPIDLE", KEEP_IDLE),
    ("TCP_KEEPALIVE", KEEP_IDLE),
    ("TCP_KEEPINTVL", KEEP_INTERVAL),
    ("TCP_KEEPCNT", KEEP_COUNT),
)


def keepalive_socket(addr_info: tuple[Any, ...]) -> socket.socket:
    """A connector's socket_factory: aiohttp's own socket with TCP keepalive on."""
    family, kind, proto, _, _ = addr_info
    sock = socket.socket(family=family, type=kind, proto=proto)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in _TCP_KEEP:
        option = getattr(socket, name, None)
        if option is not None:
            sock.setsockopt(socket.IPPROTO_TCP, option, value)
    return sock


def connector(tls: ssl.SSLContext | bool, limit: int = 100) -> aiohttp.TCPConnector:
    """A node session's connector: the orchestrator's TLS check (`tls`), keepalive sockets."""
    return aiohttp.TCPConnector(ssl=tls, limit=limit, socket_factory=keepalive_socket)


class Beat:
    """The heartbeat's own session: one connection, kept between beats while they pass."""

    def __init__(self) -> None:
        self.session: aiohttp.ClientSession | None = None
        self.tls: ssl.SSLContext | bool = True

    def open(self, tls: ssl.SSLContext | bool) -> None:
        self.tls = tls
        self.session = aiohttp.ClientSession(connector=connector(tls, limit=1))

    async def renew(self) -> None:
        """After a failed beat: drop the connection; the next beat opens a new one."""
        if self.session is not None:
            await self.session.close()
            self.open(self.tls)

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()
            self.session = None
