"""The long-running service.

* Listens to the companion all the time and learns routes from repeater adverts.
* Checks pending rows inside CHECK_WINDOW.
* Takes commands on a Unix socket (CONTROL_SOCKET), so `ask`, `check-now`,
  `listen` and `status` run on the service's own connection instead of
  needing it to be stopped. See control.py for the protocol.
"""
from __future__ import annotations

import asyncio
import logging
import signal
import time as _time
from datetime import date, datetime, time, timedelta

from . import control, web
from .config import Config
from .paths import PathCache, describe_advert
from .radio import Radio, RadioError
from .registry import Entry, Registry, RegistryError
from .verifier import RESULT_TEXT, check_entry, node_label, run_cycle

log = logging.getLogger(__name__)
advert_log = logging.getLogger("meshauth.adverts")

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


class Service:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.registry = Registry(cfg.admins_csv)
        self.cache = PathCache(cfg.path_cache)
        self.radio: Radio | None = None
        self.companion = ""
        self.radio_lock = asyncio.Lock()  # one owner request on air at a time
        self.cycle: asyncio.Task | None = None
        self.cycle_kind = ""
        self.done_for: date | None = None
        self.known: dict[str, Entry] = {}
        self.started = _time.time()
        self.adverts_heard = 0
        self.connected_since: float | None = None

    # -- state ---------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self.radio is not None and self.radio.mc is not None and not self.radio.lost.is_set()

    def reload_registry(self) -> None:
        try:
            entries, _ = self.registry.load()
            self.known = {e.public_key: e for e in entries}
        except RegistryError as e:
            log.warning("%s", e)

    def on_raw(self, raw: bytes) -> None:
        seen = self.cache.observe(raw)
        if seen is None:
            return
        advert, stored = seen
        self.adverts_heard += 1
        entry = self.known.get(advert.key)
        status = ("verified" if entry.verified else "pending") if entry else None
        advert_log.log(logging.INFO if stored else logging.DEBUG, describe_advert(advert, stored, status))

    def status(self) -> dict:
        start, end = self.cfg.check_window
        now = _time.time()
        return {
            "companion": self.companion or None,
            "connected": self.connected,
            "connected_minutes": round((now - self.connected_since) / 60) if self.connected and self.connected_since else None,
            "uptime_hours": round((now - self.started) / 3600, 1),
            "adverts_heard": self.adverts_heard,
            "routes_known": len(self.cache.paths),
            "rows": len(self.known),
            "rows_with_route": sum(1 for k in self.known if self.cache.get(k, self.cfg.path_max_age_days)),
            "pending": sum(1 for e in self.known.values() if not e.verified),
            "verified": sum(1 for e in self.known.values() if e.verified),
            "path_max_age_days": self.cfg.path_max_age_days,
            "window": f"{start:%H:%M}-{end:%H:%M}",
            "in_window": in_window(datetime.now().time(), start, end),
            "window_done": self.done_for == window_started_on(datetime.now(), start, end),
            "check": self.cycle_kind if self.cycle_running else None,
        }

    def status_text(self) -> str:
        s = self.status()
        if not s["connected"]:
            link = "NOT connected – retrying"
        elif s["connected_minutes"] is not None:
            link = f"connected for {s['connected_minutes']} min"
        else:
            link = "connected"
        lines = [
            f"companion:   {s['companion'] or '?'} – {link}",
            f"uptime:      {s['uptime_hours']} h, {s['adverts_heard']} repeater adverts heard",
            f"routes:      {s['routes_known']} repeaters known, {s['rows_with_route']} of {s['rows']} CSV rows have a route",
            f"csv:         {s['rows']} rows, {s['pending']} pending",
            f"window:      {s['window']}, " + ("tonight's check done" if s["window_done"] else "not run yet for this window"),
            "check:       " + (f"{s['check']} check running" if s["check"] else "idle"),
        ]
        if self.cfg.web_enabled:
            lines.append(f"web:         http://<this machine>:{self.cfg.web_port}/")
        return "\n".join(lines)

    # -- checks --------------------------------------------------------------

    @property
    def cycle_running(self) -> bool:
        return self.cycle is not None and not self.cycle.done()

    def start_cycle(self, kind: str) -> asyncio.Task:
        """Start a check of all pending rows. kind: 'nightly' or 'manual'."""
        if self.cycle_running:
            return self.cycle
        radio = self.radio
        start, end = self.cfg.check_window
        night = window_started_on(datetime.now(), start, end)

        def should_stop() -> bool:
            if radio.lost.is_set():
                return True
            return kind == "nightly" and not in_window(datetime.now().time(), start, end)

        async def go() -> dict[str, int]:
            counts = await run_cycle(self.cfg, radio, self.registry, self.cache, should_stop, self.radio_lock)
            if kind == "nightly" and not radio.lost.is_set():
                self.done_for = night
            self.reload_registry()
            return counts

        self.cycle_kind = kind
        self.cycle = asyncio.create_task(go())
        self.cycle.add_done_callback(self._cycle_done)
        return self.cycle

    @staticmethod
    def _cycle_done(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception():
            log.warning("Check stopped: %s", task.exception())

    async def ask(self, key: str) -> str:
        if not self.connected:
            raise RadioError("the service is not connected to the companion right now")
        entry = self.known.get(key) or Entry(key, "-", False, 0)
        label = node_label(entry, self.cache)
        if self.radio_lock.locked():
            log.info("%s: radio busy – waiting for the current node to finish", label)
        async with self.radio_lock:
            result = await check_entry(self.radio, self.cache, entry, self.cfg, label)
        if result.reply:
            return f"name:       {result.reply.name}\nowner info: {result.reply.owner_info}"
        return f"No owner info ({RESULT_TEXT.get(result.status, result.status)})"

    # -- main loop -----------------------------------------------------------

    async def run(self) -> None:
        self.reload_registry()
        start, end = self.cfg.check_window
        server = await control.serve(self)
        web_runner = await web.start(self) if self.cfg.web_enabled else None
        log.info("Checks run between %s and %s; outside that the service only listens for adverts",
                 start.strftime("%H:%M"), end.strftime("%H:%M"))
        log.info("Commands: python -m meshauth status|ask|check-now|listen (socket %s)", self.cfg.control_socket)
        try:
            await self._radio_loop()
        finally:
            server.close()
            control.cleanup(self.cfg)
            if web_runner:
                await web_runner.cleanup()

    async def _radio_loop(self) -> None:
        start, end = self.cfg.check_window
        backoff = 1
        while True:
            radio = Radio(self.cfg)
            self.radio = radio
            try:
                self.companion = await radio.connect(on_raw_packet=self.on_raw)
                self.connected_since = _time.time()
                log.info("Connected to companion %r", self.companion)
                backoff = 1
                while not radio.lost.is_set():
                    now = datetime.now()
                    if (in_window(now.time(), start, end) and not self.cycle_running
                            and self.done_for != window_started_on(now, start, end)):
                        self.start_cycle("nightly")
                    self.reload_registry()
                    self.cache.prune(self.cfg.path_max_age_days)
                    self.cache.save()
                    try:
                        await asyncio.wait_for(radio.lost.wait(), timeout=TICK_SECONDS)
                    except asyncio.TimeoutError:
                        if not self.radio_lock.locked() and not await radio.ping():
                            log.warning("Companion does not answer keepalive")
                            break
                log.warning("Lost the connection to the companion")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 – OSError, timeouts, protocol errors …
                log.warning("Companion error: %s", e or type(e).__name__)
            finally:
                radio.lost.set()
                if self.cycle_running:
                    self.cycle.cancel()  # resumes after reconnect (nightly) – rows done are saved
                    # let ask_owner put the contact back before the link closes
                    await asyncio.wait({self.cycle}, timeout=10)
                self.cache.save()
                await radio.close()
            log.info("Retrying in %ss", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


async def run_service(cfg: Config) -> None:
    Registry(cfg.admins_csv).load()  # fail fast on a broken file
    # `docker stop` / systemd send SIGTERM. As PID 1 in a container, Python
    # ignores it by default and gets killed 10 s later (exit 137) without
    # saving routes or restoring contacts. Turn it into a normal shutdown.
    main = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, main.cancel)
    try:
        await Service(cfg).run()
    except asyncio.CancelledError:
        log.info("Stopped")
