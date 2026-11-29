"""Check each pending row: ask the repeater for its owner info and look for the code."""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .config import Config
from .paths import PathCache
from .radio import OwnerReply, Radio, RadioError, Route
from .registry import Entry, Registry

log = logging.getLogger(__name__)

ZERO_HOP: Route = ("", 0)

VERIFIED = "verified"
CODE_MISSING = "code_missing"
NO_ANSWER = "no_answer"


def _normalise(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def code_matches(code: str, owner_info: str) -> bool:
    """True if *code* appears in the owner info (case and spaces ignored)."""
    code = _normalise(code)
    return bool(code) and code in _normalise(owner_info)


@dataclass
class CheckResult:
    status: str  # VERIFIED, CODE_MISSING, NO_ANSWER or "error: ..."
    reply: OwnerReply | None = None


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


async def candidate_routes(radio: Radio, cache: PathCache, key: str, cfg: Config) -> list[tuple[str, Route]]:
    """Routes worth trying, best first, without duplicates."""
    found: list[tuple[str, Route]] = []
    heard = cache.get(key, cfg.path_max_age_days)
    if heard:
        found.append(("advert heard by service", heard.route_to_node()))
    try:
        fw = await radio.firmware_advert_route(key)
        if fw:
            found.append(("companion's advert table", fw))
    except Exception as e:  # noqa: BLE001
        log.debug("get_advert_path failed for %s: %s", key[:8], e)
    stored = radio.contact_route(key)
    if stored:
        found.append(("contact's stored path", stored))
    found.append(("zero hop (neighbour)", ZERO_HOP))

    unique, seen = [], set()
    for label, route in found:
        if route not in seen:
            seen.add(route)
            unique.append((label, route))
    return unique[: cfg.max_attempts_per_node]


async def check_entry(radio: Radio, cache: PathCache, entry: Entry, cfg: Config) -> CheckResult:
    routes = await candidate_routes(radio, cache, entry.public_key, cfg)
    errors = []
    for n, (label, route) in enumerate(routes):
        if n:
            await asyncio.sleep(cfg.request_spacing_seconds)
        hops = len(route[0]) // (2 * (route[1] + 1))
        log.info("%s: asking via %s (%d hops)", entry.short_key, label, hops)
        try:
            reply = await radio.ask_owner(entry.public_key, route)
        except RadioError as e:
            errors.append(str(e))
            log.warning("%s: %s", entry.short_key, e)
            continue
        if reply is None:
            continue
        log.info("%s: %r answered, owner info %r", entry.short_key, reply.name, reply.owner_info)
        if code_matches(entry.admin_code, reply.owner_info):
            return CheckResult(VERIFIED, reply)
        return CheckResult(CODE_MISSING, reply)
    if len(errors) == len(routes):  # never got a request out
        return CheckResult(f"error: {errors[-1]}")
    return CheckResult(NO_ANSWER)


async def run_cycle(
    cfg: Config,
    radio: Radio,
    registry: Registry,
    cache: PathCache,
    should_stop: Callable[[], bool] = lambda: False,
) -> dict[str, int]:
    """Check every pending row once. Returns a count per result."""
    entries, warnings = registry.load()
    for w in warnings:
        log.warning("%s: %s", registry.path.name, w)
    todo = [e for e in entries if cfg.recheck_verified or not e.verified]
    # Nodes we have a fresh route to first; they are the likely successes.
    todo.sort(key=lambda e: cache.get(e.public_key, cfg.path_max_age_days) is None)
    log.info("Check started: %d of %d rows to check", len(todo), len(entries))

    counts: dict[str, int] = {}
    for i, entry in enumerate(todo):
        if should_stop():
            log.info("Check window closed – %d rows left for next time", len(todo) - i)
            break
        if i:
            await asyncio.sleep(cfg.request_spacing_seconds)
        if len(_normalise(entry.admin_code)) < 6:
            log.warning("%s: admin_code %r is very short – it could match by accident", entry.short_key, entry.admin_code)
        result = await check_entry(radio, cache, entry, cfg)
        counts[result.status] = counts.get(result.status, 0) + 1

        update: dict[str, str | bool] = {"last_checked": now_iso(), "last_result": result.status}
        if result.reply:
            update["node_name"] = result.reply.name
        # A verified row is never set back to false: the owner may remove the
        # code once verified. With RECHECK_VERIFIED, last_result still shows it.
        if result.status == VERIFIED:
            update["verified"] = True
            if not entry.verified:
                update["verified_at"] = update["last_checked"]
                log.info("%s: ✔ admin verified (%s)", entry.short_key, result.reply.name)
        registry.update(entry.public_key, **update)

    log.info("Check finished: %s", ", ".join(f"{k}={v}" for k, v in counts.items()) or "nothing to do")
    return counts
