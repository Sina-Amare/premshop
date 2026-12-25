"""HTTPS calls to outside services that end on time, however slowly the answer comes.

A socket's own timeout starts again with every byte, so an answer that drips in would hold
its caller, and with it a worker thread, for hours.
"""

from __future__ import annotations

import socket
import time
from base64 import b64encode
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from http.client import HTTPSConnection
from threading import Timer
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies, proxy_bypass


def proxy_to(host: str) -> tuple[str, int, dict[str, str]] | None:
    """The proxy on the way to this host, as name, port and headers, or None for no proxy."""
    # The system's, as the urllib client honoured it: a VPN in proxy mode, or a relay set up
    # as one.
    proxy = getproxies().get("https")
    if not proxy or proxy_bypass(host):
        return None
    address = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
    headers = {}
    if address.username:
        login = f"{unquote(address.username)}:{unquote(address.password or '')}"
        headers["Proxy-Authorization"] = f"Basic {b64encode(login.encode()).decode()}"
    return address.hostname or "", address.port or 80, headers


def open_connection(host: str, timeout: float) -> HTTPSConnection:
    if proxy := proxy_to(host):
        name, port, headers = proxy
        connection = HTTPSConnection(name, port, timeout=timeout)
        connection.set_tunnel(host, 443, headers=headers)
        return connection
    return HTTPSConnection(host, timeout=timeout)


@contextmanager
def cut_after(connection: HTTPSConnection, seconds: float) -> Iterator[None]:
    """Close the line after `seconds`; whoever waits on it then gets its usual error."""
    at_start = connection.sock

    def cut() -> None:
        # An answer that ends its connection has already taken the socket out of it.
        sock = connection.sock or at_start
        if sock is not None:
            with suppress(OSError):
                # Not TLS's own shutdown, which would take the stream from under its reader.
                socket.socket.shutdown(sock, socket.SHUT_RDWR)

    timer = Timer(seconds, cut)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        timer.join()


def fetch(
    connection: HTTPSConnection,
    method: str,
    path: str,
    *,
    headers: dict[str, str],
    body: bytes | None = None,
    seconds: float,
    limit: int,
) -> tuple[int, bytes]:
    """One request on a new connection: its status and at most `limit` bytes of its answer.
    `seconds` is for all of it, the word with a proxy included."""
    end = time.monotonic() + seconds
    try:
        with cut_after(connection, seconds):
            connection.connect()
        with cut_after(connection, max(0, end - time.monotonic())):
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return response.status, response.read(limit)
    finally:
        connection.close()
