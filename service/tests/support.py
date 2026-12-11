"""Shared by the test modules: import path, data files, small helpers."""

from __future__ import annotations

import errno
import http.client
import json
import socket
import sys
import time
from pathlib import Path

SERVICE_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = SERVICE_DIR.parent / "data"
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

from countersign.runtime import Runtime  # noqa: E402


def _load(name: str) -> dict:
    return json.loads((DATA_DIR / name).read_text(encoding="utf-8"))


POLICY = _load("policy.json")
ERP = _load("erp.json")
CASE_SET = _load("cases.json")
CASES = {case["id"]: case for case in CASE_SET["cases"]}

# docs/engine-contract.md, section 14.
CHAIN_HEAD = "1831e5998435bf365872df1b844ca98904e77e6a5b938853254291f2738a21e2"


def new_runtime(options: dict | None = None, store=None) -> Runtime:
    return Runtime(POLICY, ERP, options, store=store)


# Only a bound for a server that never answers; no test depends on it elapsing.
CLIENT_TIMEOUT = 120
# connect() can fail for want of a local port: every closed connection keeps its address pair
# for a while (TIME_WAIT, two minutes on Windows), and a machine that opens many short
# connections runs out of them. Windows reports WSAEADDRINUSE (10048), others EADDRNOTAVAIL.
# It says nothing about the server and passes by itself.
NO_LOCAL_PORT = frozenset({errno.EADDRINUSE, errno.EADDRNOTAVAIL, 10048, 10049})
CONNECT_ATTEMPTS = 60
CONNECT_PAUSE = 0.25


def connect(address: tuple, timeout: float | None = CLIENT_TIMEOUT, source_address=None) -> socket.socket:
    """socket.create_connection for tests: waits out a shortage of local ports, for at most
    CONNECT_ATTEMPTS * CONNECT_PAUSE seconds. Any other failure, a refused connection
    included, is raised at once. Every connection a test opens goes through here."""
    for attempt in range(1, CONNECT_ATTEMPTS + 1):
        try:
            return socket.create_connection(address, timeout)
        except OSError as err:
            if (getattr(err, "winerror", None) or err.errno) not in NO_LOCAL_PORT or attempt == CONNECT_ATTEMPTS:
                raise
            time.sleep(CONNECT_PAUSE)
    raise AssertionError("unreachable")


def _open(address: tuple, timeout: float | None = CLIENT_TIMEOUT, source_address=None) -> socket.socket:
    return connect(address, timeout)  # looked up at call time, so a test can stand in for it


_plain_init = http.client.HTTPConnection.__init__


def _init(self, *args, **kwargs) -> None:
    _plain_init(self, *args, **kwargs)
    self._create_connection = _open


# http.client, and urllib on top of it, open their sockets through the hook each connection
# object carries; this points it at connect() for every connection made in a test process.
http.client.HTTPConnection.__init__ = _init


def types(events: list[dict]) -> list[str]:
    return [event["type"] for event in events]
