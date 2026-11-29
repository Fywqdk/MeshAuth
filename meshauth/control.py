"""Control socket: send commands to the running service.

Protocol – JSON lines over a Unix socket:

    client → {"cmd": "status" | "ask" | "check-now" | "listen", "key": "...", "minutes": 30}
    service → {"log": "<formatted log line>"}            (zero or more, while it works)
    service → {"done": true, "ok": true|false, "text": "..."}

While a command runs, the service streams its own log lines back (for
`listen`: only the advert lines). If the client goes away, `ask` and
`check-now` still finish in the service; only the stream stops.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from typing import TYPE_CHECKING

from .config import Config
from .radio import RadioError
from .registry import PUBKEY_RE

if TYPE_CHECKING:
    from .service import Service

log = logging.getLogger(__name__)

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
MAX_LISTEN_MINUTES = 24 * 60


class _StreamHandler(logging.Handler):
    """Copies log records to one connected client."""

    def __init__(self, writer: asyncio.StreamWriter):
        super().__init__(logging.INFO)
        self.writer = writer
        self.setFormatter(logging.Formatter(LOG_FORMAT))

    def emit(self, record: logging.LogRecord) -> None:
        if self.writer.is_closing():
            return
        try:
            self.writer.write((json.dumps({"log": self.format(record)}) + "\n").encode())
        except Exception:  # noqa: BLE001
            pass


def ensure_info_flows(logger: logging.Logger) -> None:
    """Make INFO records from *logger* reach extra handlers (clients, web page).

    LOG_LEVEL may be WARNING for the service's own output; someone following
    a command or the web page still wants to see progress. The stderr
    handler keeps filtering at LOG_LEVEL.
    """
    if logger.getEffectiveLevel() > logging.INFO:
        root = logging.getLogger()
        for h in root.handlers:
            if h.level == logging.NOTSET:
                h.setLevel(root.getEffectiveLevel())
        logger.setLevel(logging.INFO)


class _Attached:
    """Attach a client's handler to a logger for the duration of a command."""

    def __init__(self, logger: logging.Logger, handler: logging.Handler):
        self.logger, self.handler = logger, handler

    def __enter__(self):
        ensure_info_flows(self.logger)
        self.logger.addHandler(self.handler)
        return self

    def __exit__(self, *exc):
        self.logger.removeHandler(self.handler)


def socket_in_use(path: str) -> bool:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


async def serve(service: "Service") -> asyncio.AbstractServer:
    path = service.cfg.control_socket
    if os.path.exists(path):
        if socket_in_use(path):
            raise SystemExit(f"Another MeshAuth service is already running (socket {path})")
        os.unlink(path)  # left over from a crash
    server = await asyncio.start_unix_server(lambda r, w: _handle(service, r, w), path=path)
    os.chmod(path, 0o660)
    return server


def cleanup(cfg: Config) -> None:
    try:
        os.unlink(cfg.control_socket)
    except OSError:
        pass


async def _handle(service: "Service", reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    def send(obj: dict) -> None:
        if not writer.is_closing():
            writer.write((json.dumps(obj) + "\n").encode())

    handler = _StreamHandler(writer)
    logger = logging.getLogger("meshauth")
    client_gone: asyncio.Future | None = None
    try:
        line = await asyncio.wait_for(reader.readline(), timeout=10)
        req = json.loads(line or b"{}")
        cmd = req.get("cmd")

        # The client closing the connection ends a stream early (Ctrl+C on `listen`).
        client_gone = asyncio.ensure_future(reader.read())

        if cmd == "status":
            send({"done": True, "ok": True, "text": service.status_text()})

        elif cmd == "ask":
            key = str(req.get("key", "")).strip().lower()
            if not PUBKEY_RE.match(key):
                send({"done": True, "ok": False, "text": "public_key must be the full key, 64 hex characters"})
                return
            with _Attached(logger, handler):
                try:
                    text = await service.ask(key)
                    send({"done": True, "ok": True, "text": text})
                except RadioError as e:
                    send({"done": True, "ok": False, "text": str(e)})

        elif cmd == "check-now":
            if not service.connected:
                send({"done": True, "ok": False, "text": "the service is not connected to the companion right now"})
                return
            if service.cycle_running:
                send({"log": f"A {service.cycle_kind} check is already running – following it"})
            task = service.start_cycle("manual")
            with _Attached(logger, handler):
                await asyncio.wait({task, client_gone}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                ok = not task.cancelled() and task.exception() is None
                text = "Check finished" if ok else "Check stopped (see the log)"
                send({"done": True, "ok": ok, "text": text})

        elif cmd == "listen":
            minutes = min(float(req.get("minutes") or 30), MAX_LISTEN_MINUTES)
            before = len(service.cache.paths)
            send({"log": f"Listening for repeater adverts for {minutes:g} min via the service … (Ctrl+C to stop)"})
            send({"log": "★ = repeater in the CSV"})
            with _Attached(logging.getLogger("meshauth.adverts"), handler):
                await asyncio.wait({client_gone}, timeout=minutes * 60)
            send({"done": True, "ok": True,
                  "text": f"Routes known: {len(service.cache.paths)} ({len(service.cache.paths) - before:+d})"})

        else:
            send({"done": True, "ok": False, "text": f"unknown command {cmd!r}"})
    except (asyncio.TimeoutError, json.JSONDecodeError):
        send({"done": True, "ok": False, "text": "bad request"})
    except Exception as e:  # noqa: BLE001
        log.warning("Control command failed: %s", e)
        send({"done": True, "ok": False, "text": f"error: {e}"})
    finally:
        if client_gone:
            client_gone.cancel()
        try:
            await writer.drain()
            writer.close()
        except Exception:  # noqa: BLE001
            pass


# -- client side --------------------------------------------------------------

async def call(cfg: Config, request: dict) -> bool | None:
    """Send *request* to the running service and print what comes back.

    Returns ok (True/False), or None if no service is running.
    """
    path = cfg.control_socket
    if not os.path.exists(path):
        return None
    try:
        reader, writer = await asyncio.open_unix_connection(path)
    except OSError:
        return None  # stale socket – no service behind it
    writer.write((json.dumps(request) + "\n").encode())
    await writer.drain()
    ok = False
    try:
        while line := await reader.readline():
            msg = json.loads(line)
            if "log" in msg:
                print(msg["log"], flush=True)
            if msg.get("done"):
                print(msg.get("text", ""), flush=True)
                ok = bool(msg.get("ok"))
                break
    finally:
        writer.close()
    return ok
