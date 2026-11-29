"""Check each pending row: ask the repeater for its owner info and look for the code."""
from __future__ import annotations

import asyncio
import logging
import re
import time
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
RESULT_TEXT = {
    VERIFIED: "✔ verified – the code is in the owner info",
    CODE_MISSING: "✘ answered, but the code is not in the owner info",
    NO_ANSWER: "✘ no answer",
}


def _normalise(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def code_matches(code: str, owner_info: str) -> bool:
    """True if *code* appears in the owner info as a word of its own.

    Case is ignored, and so are spaces typed inside the code. The code must
    not be glued to other letters or digits, so a short code like "ABCDE"
    does not match by accident inside "XABCDEX".
    """
    chars = _normalise(code)
    if not chars:
        return False
    pattern = r"(?<![0-9a-z])" + r"\s*".join(map(re.escape, chars)) + r"(?![0-9a-z])"
    return re.search(pattern, owner_info.casefold()) is not None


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


def _hops(route: Route) -> int:
    return len(route[0]) // (2 * (route[1] + 1))


def node_label(entry: Entry, cache: PathCache) -> str:
    heard = cache.paths.get(entry.public_key)
    name = entry.name or (heard.name if heard else "")
    return f"{name} ({entry.short_key})" if name else entry.short_key


async def check_entry(radio: Radio, cache: PathCache, entry: Entry, cfg: Config, label: str = "") -> CheckResult:
    """Ask one node, trying each known route until it answers or its time is up."""
    label = label or entry.short_key
    deadline = time.monotonic() + cfg.node_timeout_seconds
    routes = await candidate_routes(radio, cache, entry.public_key, cfg)
    log.info("%s: %d route(s) to try: %s", label, len(routes),
             "; ".join(f"{name} ({_hops(r)} hops)" for name, r in routes))
    errors, tried = [], 0
    for n, (route_name, route) in enumerate(routes):
        if n:
            if deadline - time.monotonic() < cfg.request_spacing_seconds + cfg.min_reply_timeout_seconds:
                log.info("%s: out of time (NODE_TIMEOUT_SECONDS=%d) – moving on", label, cfg.node_timeout_seconds)
                break
            log.info("%s: pausing %d s before the next route", label, cfg.request_spacing_seconds)
            await asyncio.sleep(cfg.request_spacing_seconds)
        remaining = deadline - time.monotonic()
        log.info("%s: attempt %d/%d via %s, %d hops [%s]", label, n + 1, len(routes), route_name,
                 _hops(route), route[0] or "direct")
        tried += 1
        try:
            reply = await radio.ask_owner(
                entry.public_key, route,
                max_wait=max(cfg.min_reply_timeout_seconds, min(cfg.max_reply_timeout_seconds, remaining)),
                label=label,
            )
        except RadioError as e:
            errors.append(str(e))
            log.warning("%s: %s", label, e)
            continue
        if reply is None:
            continue
        log.info("%s: %r answered, owner info %r", label, reply.name, reply.owner_info)
        if code_matches(entry.admin_code, reply.owner_info):
            return CheckResult(VERIFIED, reply)
        return CheckResult(CODE_MISSING, reply)
    if tried and len(errors) == tried:  # never got a request out
        return CheckResult(f"error: {errors[-1]}")
    return CheckResult(NO_ANSWER)


async def run_cycle(
    cfg: Config,
    radio: Radio,
    registry: Registry,
    cache: PathCache,
    should_stop: Callable[[], bool] = lambda: False,
    lock: asyncio.Lock | None = None,
) -> dict[str, int]:
    """Check every pending row once. Returns a count per result.

    *lock* is held while a node is being asked, so other users of the radio
    (a manual `ask` sent to the service) slot in between nodes.
    """
    lock = lock or asyncio.Lock()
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
            log.info("Pausing %d s before the next node", cfg.request_spacing_seconds)
            await asyncio.sleep(cfg.request_spacing_seconds)
        label = node_label(entry, cache)
        log.info("── [%d/%d] %s", i + 1, len(todo), label)
        if len(_normalise(entry.admin_code)) < 4:
            log.warning("%s: admin_code %r is very short – it could match by accident", label, entry.admin_code)
        started = time.monotonic()
        async with lock:
            result = await check_entry(radio, cache, entry, cfg, label)
        counts[result.status] = counts.get(result.status, 0) + 1
        log.info("── [%d/%d] %s: %s (%.0f s)", i + 1, len(todo), label, RESULT_TEXT.get(result.status, result.status),
                 time.monotonic() - started)

        update: dict[str, str | bool] = {"last_checked": now_iso(), "last_result": result.status}
        if result.reply:
            update["node_name"] = result.reply.name
        # A verified row is never set back to false: the owner may remove the
        # code once verified. With RECHECK_VERIFIED, last_result still shows it.
        if result.status == VERIFIED:
            update["verified"] = True
            if not entry.verified:
                update["verified_at"] = update["last_checked"]
        registry.update(entry.public_key, **update)

    log.info("Check finished: %s", ", ".join(f"{k}={v}" for k, v in counts.items()) or "nothing to do")
    return counts
