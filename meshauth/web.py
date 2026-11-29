"""Small web interface, served by the running service.

    GET  /               the page (web/index.html)
    GET  /api/overview   service status + all nodes in the CSV (no codes)
    POST /api/claim      {"public_key", "name", "companion_id"?} → the node's 5-character code
    GET  /api/heard      every repeater heard recently (from the route cache)
    GET  /api/log        live log as Server-Sent Events (last lines first)

There is no login. It is meant for the LAN; put it behind a reverse proxy
with authentication before it faces the internet.
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web

from .control import LOG_FORMAT, ensure_info_flows
from .registry import COMPANION_ID_RE, PUBKEY_RE, RegistryError, clean_text, parse_bool
from .verifier import now_iso

if TYPE_CHECKING:
    from .service import Service

log = logging.getLogger(__name__)

PAGE = Path(__file__).with_name("web") / "index.html"
LOG_BACKLOG = 300


class LogFeed(logging.Handler):
    """Keeps the last log lines and fans new ones out to open pages."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.setFormatter(logging.Formatter(LOG_FORMAT, "%H:%M:%S"))
        self.lines: collections.deque[str] = collections.deque(maxlen=LOG_BACKLOG)
        self.listeners: set[asyncio.Queue[str]] = set()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
        except Exception:  # noqa: BLE001
            return
        self.lines.append(line)
        for q in list(self.listeners):
            if q.qsize() < 1000:
                q.put_nowait(line)


def node_rows(service: "Service") -> list[dict]:
    cfg, cache = service.cfg, service.cache
    out = []
    for r in service.registry.rows():
        key = r.get("public_key", "").lower()
        if not PUBKEY_RE.match(key):
            continue
        heard = cache.get(key, cfg.path_max_age_days)
        out.append({
            "public_key": key,
            "name": r.get("node_name") or (cache.paths[key].name if key in cache.paths else ""),
            "claimed_by": r.get("claimed_by", ""),
            "claimed_id": r.get("claimed_id", "")[:8],
            "claimed_at": r.get("claimed_at", ""),
            "verified": parse_bool(r.get("verified")),
            "verified_at": r.get("verified_at", ""),
            "last_checked": r.get("last_checked", ""),
            "last_result": r.get("last_result", ""),
            "route": {
                "hops": len(heard.hops),
                "heard_minutes_ago": round((time.time() - heard.heard_at) / 60),
            } if heard else None,
        })
    out.sort(key=lambda n: (not n["verified"], (n["name"] or n["public_key"]).casefold()))
    return out


def heard_rows(service: "Service") -> list[dict]:
    """Every repeater whose advert gave a route within PATH_MAX_AGE_DAYS."""
    cfg, now = service.cfg, time.time()
    out = []
    for key, p in service.cache.paths.items():
        if now - p.heard_at > cfg.path_max_age_days * 86400:
            continue
        entry = service.known.get(key)
        out.append({
            "public_key": key,
            "name": p.name,
            "hops": len(p.hops),
            "hash_size": p.hash_size,
            "heard_minutes_ago": round((now - p.heard_at) / 60),
            "status": ("verified" if entry.verified else "pending") if entry else None,
        })
    out.sort(key=lambda n: (n["hops"], (n["name"] or n["public_key"]).casefold()))
    return out


def make_app(service: "Service") -> web.Application:
    feed = LogFeed()
    logger = logging.getLogger("meshauth")
    ensure_info_flows(logger)
    logger.addHandler(feed)

    async def page(_req: web.Request) -> web.Response:
        return web.Response(text=PAGE.read_text(encoding="utf-8"), content_type="text/html")

    async def overview(_req: web.Request) -> web.Response:
        try:
            nodes = node_rows(service)
        except RegistryError as e:
            return web.json_response({"status": service.status(), "nodes": [], "error": str(e)})
        return web.json_response({"status": service.status(), "nodes": nodes})

    async def heard(_req: web.Request) -> web.Response:
        return web.json_response({"repeaters": heard_rows(service)})

    async def claim(req: web.Request) -> web.Response:
        try:
            body = await req.json()
        except (json.JSONDecodeError, ValueError):
            return web.json_response({"error": "Invalid request"}, status=400)
        key = re.sub(r"\s+", "", str(body.get("public_key", ""))).lower()
        name = clean_text(str(body.get("name", "")))
        companion = re.sub(r"\s+", "", str(body.get("companion_id", ""))).lower()
        if not PUBKEY_RE.match(key):
            return web.json_response(
                {"error": "The public key must be the node's full key: 64 characters, 0-9 and a-f."}, status=400)
        if not name:
            return web.json_response({"error": "Enter your name."}, status=400)
        if companion and not COMPANION_ID_RE.match(companion):
            return web.json_response(
                {"error": "The companion ID must be your companion's public key (at least the first 8 characters, 0-9 and a-f)."},
                status=400)
        try:
            code, existing = service.registry.claim(key, name, companion, now_iso())
        except RegistryError as e:
            return web.json_response({"error": str(e)}, status=500)
        service.reload_registry()
        heard = service.cache.get(key, service.cfg.path_max_age_days)
        if not existing:
            log.info("New code for %s%s, claimed by %s", key[:8],
                     f" ({heard.name})" if heard and heard.name else "", name)
        entry = service.known.get(key)
        return web.json_response({
            "code": code,
            "existing": existing,
            "verified": bool(entry and entry.verified),
            "node_name": heard.name if heard else "",
            "route_known": heard is not None,
            "window": service.status()["window"],
        })

    async def log_stream(req: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        })
        await resp.prepare(req)
        q: asyncio.Queue[str] = asyncio.Queue()
        backlog = list(feed.lines)
        feed.listeners.add(q)
        try:
            for line in backlog:
                await resp.write(f"data: {json.dumps(line)}\n\n".encode())
            while True:
                try:
                    line = await asyncio.wait_for(q.get(), timeout=20)
                    await resp.write(f"data: {json.dumps(line)}\n\n".encode())
                except asyncio.TimeoutError:
                    await resp.write(b": keep-alive\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            feed.listeners.discard(q)
        return resp

    async def on_cleanup(_app: web.Application) -> None:
        logger.removeHandler(feed)

    app = web.Application()
    app.router.add_get("/", page)
    app.router.add_get("/api/overview", overview)
    app.router.add_get("/api/heard", heard)
    app.router.add_post("/api/claim", claim)
    app.router.add_get("/api/log", log_stream)
    app.on_cleanup.append(on_cleanup)
    return app


async def start(service: "Service") -> web.AppRunner:
    runner = web.AppRunner(make_app(service), access_log=None, shutdown_timeout=1)
    await runner.setup()
    site = web.TCPSite(runner, service.cfg.web_host, service.cfg.web_port)
    await site.start()
    log.info("Web interface on http://%s:%d/", service.cfg.web_host, service.cfg.web_port)
    return runner
