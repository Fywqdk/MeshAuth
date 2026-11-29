"""The long-running service: learn routes all day, check codes at night."""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta

from .config import Config
from .paths import PathCache
from .radio import Radio
from .registry import Registry
from .verifier import run_cycle

log = logging.getLogger(__name__)

TICK_SECONDS = 60


def in_window(t: time, start: time, end: time) -> bool:
    if start <= end:
        return start <= t < end
    return t >= start or t < end  # window crosses midnight


def window_started_on(now: datetime, start: time, end: time) -> date:
    """The date the current window began (yesterday, if it crossed midnight)."""
    if start > end and now.time() < end:
        return now.date() - timedelta(days=1)
    return now.date()


async def run_service(cfg: Config) -> None:
    registry = Registry(cfg.admins_csv)
    registry.load()  # fail fast on a broken file
    cache = PathCache(cfg.path_cache)
    start, end = cfg.check_window
    log.info("Checks run between %s and %s; outside that the service only listens for adverts",
             start.strftime("%H:%M"), end.strftime("%H:%M"))

    done_for: date | None = None
    backoff = 1
    while True:
        radio = Radio(cfg)
        try:
            name = await radio.connect(on_raw_packet=cache.observe)
            log.info("Connected to companion %r", name)
            backoff = 1
            while not radio.lost.is_set():
                now = datetime.now()
                if in_window(now.time(), start, end) and done_for != window_started_on(now, start, end):
                    night = window_started_on(now, start, end)
                    await run_cycle(
                        cfg, radio, registry, cache,
                        should_stop=lambda: radio.lost.is_set() or not in_window(datetime.now().time(), start, end),
                    )
                    if radio.lost.is_set():
                        break  # reconnect and carry on with the same night
                    done_for = night
                cache.prune(cfg.path_max_age_days)
                cache.save()
                try:
                    await asyncio.wait_for(radio.lost.wait(), timeout=TICK_SECONDS)
                except asyncio.TimeoutError:
                    if not await radio.ping():
                        log.warning("Companion does not answer keepalive")
                        break
            log.warning("Lost the connection to the companion")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 – OSError, timeouts, protocol errors …
            log.warning("Companion error: %s", e or type(e).__name__)
        finally:
            cache.save()
            await radio.close()
        log.info("Retrying in %ss", backoff)
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 60)
