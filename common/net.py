"""One TLS context shared by every outgoing HTTP client.

Building an httpx client loads the CA bundle into OpenSSL. On Python 3.11 / Windows that is about 0.5 s of
CPU every time, and the A2A client built two clients per message, so a single invoice spent seconds on it
(found by timing one invoice end to end: 1.3 s, of which 0.04 s was MCP calls). The context is built once per
process and handed to every client. Certificate checking stays fully on; only the loading is shared.
"""
from __future__ import annotations

import functools
import ssl

import httpx


@functools.lru_cache(maxsize=1)
def ssl_context() -> ssl.SSLContext:
    return httpx.create_ssl_context()
