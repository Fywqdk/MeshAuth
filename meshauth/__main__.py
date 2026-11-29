"""Command line entry point.

    python -m meshauth run              # the service (listen all day, check at night)
    python -m meshauth check-now        # check all pending rows right now, then exit
    python -m meshauth ask <public_key> # ask one repeater for its owner info (no CSV changes)
    python -m meshauth listen [minutes] # only learn routes from adverts for a while
    python -m meshauth paths            # show which rows have a known route
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import time
from datetime import datetime

from .config import Config
from .paths import PathCache
from .radio import Radio
from .registry import PUBKEY_RE, Entry, Registry, RegistryError
from .service import run_service
from .verifier import candidate_routes, check_entry, run_cycle


async def _with_radio(cfg: Config, cache: PathCache, fn, on_raw_packet=None):
    radio = Radio(cfg)
    name = await radio.connect(on_raw_packet=on_raw_packet or cache.observe)
    logging.getLogger("meshauth").info("Connected to companion %r", name)
    try:
        return await fn(radio)
    finally:
        cache.save()
        await radio.close()


async def cmd_check_now(cfg: Config) -> None:
    cache = PathCache(cfg.path_cache)
    await _with_radio(cfg, cache, lambda radio: run_cycle(cfg, radio, Registry(cfg.admins_csv), cache))


async def cmd_ask(cfg: Config, key: str) -> None:
    cache = PathCache(cfg.path_cache)

    async def go(radio: Radio) -> None:
        routes = await candidate_routes(radio, cache, key, cfg)
        print("Routes to try:", ", ".join(label for label, _ in routes))
        result = await check_entry(radio, cache, Entry(key, "-", False, 0), cfg)
        if result.reply:
            print(f"name:       {result.reply.name}\nowner info: {result.reply.owner_info}")
        else:
            print(f"No owner info ({result.status})")

    await _with_radio(cfg, cache, go)


async def cmd_listen(cfg: Config, minutes: float) -> None:
    cache = PathCache(cfg.path_cache)
    before = len(cache.paths)
    try:
        wanted = {e.public_key: e for e in Registry(cfg.admins_csv).load()[0]}
    except RegistryError:
        wanted = {}

    def on_raw(raw: bytes) -> None:
        seen = cache.observe(raw)
        if seen is None:
            return
        advert, stored = seen
        route = ",".join(reversed(advert.hops)) or "direct neighbour"
        entry = wanted.get(advert.key)
        mark = "★" if entry else " "
        status = f"  [in CSV, {'verified' if entry.verified else 'pending'}]" if entry else ""
        note = "" if stored else "  (repeat – kept the shorter or equal route)"
        print(
            f"{datetime.now():%H:%M:%S} {mark} {advert.name or '?':<24} {advert.key[:12]}  "
            f"{len(advert.hops)} hops [{route}]{status}{note}",
            flush=True,
        )

    async def go(_radio: Radio) -> None:
        print(f"Listening for repeater adverts for {minutes:g} min … (Ctrl+C to stop)")
        print("★ = repeater in the CSV")
        try:
            await asyncio.sleep(minutes * 60)
        finally:
            print(f"Routes known: {len(cache.paths)} ({len(cache.paths) - before:+d})")

    await _with_radio(cfg, cache, go, on_raw_packet=on_raw)


def cmd_paths(cfg: Config) -> None:
    cache = PathCache(cfg.path_cache)
    entries, warnings = Registry(cfg.admins_csv).load()
    for w in warnings:
        print("!", w)
    for e in entries:
        p = cache.get(e.public_key, cfg.path_max_age_days)
        if p:
            age = (time.time() - p.heard_at) / 3600
            route = ",".join(reversed(p.hops)) or "direct neighbour"
            info = f"{len(p.hops)} hops [{route}], heard {age:.1f} h ago"
        else:
            info = "no route heard yet"
        print(f"{e.public_key[:12]}  {'verified' if e.verified else 'pending ':8}  {info}")


def main() -> None:
    ap = argparse.ArgumentParser(prog="meshauth", description="Verify repeater owners via MeshCore owner info")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="run the service")
    sub.add_parser("check-now", help="check all pending rows now and exit")
    ask = sub.add_parser("ask", help="ask one repeater for its owner info")
    ask.add_argument("public_key")
    listen = sub.add_parser("listen", help="learn routes from adverts for a while")
    listen.add_argument("minutes", type=float, nargs="?", default=30)
    sub.add_parser("paths", help="show known routes for the rows in the CSV")
    args = ap.parse_args()

    cfg = Config()
    logging.basicConfig(level=cfg.log_level.upper(), format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if args.cmd != "paths":
        cfg.validate()
    try:
        if args.cmd == "run":
            asyncio.run(run_service(cfg))
        elif args.cmd == "check-now":
            asyncio.run(cmd_check_now(cfg))
        elif args.cmd == "ask":
            key = args.public_key.strip().lower()
            if not PUBKEY_RE.match(key):
                raise SystemExit("public_key must be the full key, 64 hex characters")
            asyncio.run(cmd_ask(cfg, key))
        elif args.cmd == "listen":
            asyncio.run(cmd_listen(cfg, args.minutes))
        elif args.cmd == "paths":
            cmd_paths(cfg)
    except RegistryError as e:
        raise SystemExit(str(e))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
