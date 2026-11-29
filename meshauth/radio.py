"""Talk to the companion node: send owner requests and hear adverts.

Owner request (anonymous request type 0x02) – what the repeater firmware does:

  * only simple_repeater answers it, and only when the request arrives with a
    DIRECT route (packet->isRouteDirect()); a flooded request is dropped;
  * it is rate limited per repeater (anon_limiter);
  * the answer is "<node name>\\n<owner info>" (owner info: max 119 chars),
    encrypted with the shared secret of the repeater's key and ours, so only
    the real repeater can produce a reply the companion accepts.

The companion sends an anonymous request along the contact's stored out path,
so before each request we put the route we want to try on the contact (adding
a temporary contact if the node is not one yet), and restore it afterwards.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Callable

from meshcore import EventType, MeshCore

from .config import Config

log = logging.getLogger(__name__)

ADV_TYPE_REPEATER = 2
PROGRESS_SECONDS = 15
Route = tuple[str, int]  # (path hex in our out-direction, path_hash_mode); ("", 0) = zero hop


@dataclass
class OwnerReply:
    name: str
    owner_info: str


class RadioError(Exception):
    pass


def parse_owner_reply(data: bytes) -> OwnerReply:
    """Parse the companion's BINARY_RESPONSE data for an owner request.

    The companion strips the repeater's 4-byte tag; what is left is the
    repeater's clock (4 bytes) followed by "<name>\\n<owner info>".
    """
    text = data[4:].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    name, _, owner = text.partition("\n")
    return OwnerReply(name.strip(), owner.strip())


def reverse_route(path_hex: str, hash_mode: int) -> Route:
    """Reverse an inbound path (hop by hop, keeping multi-byte hashes intact)."""
    size = 2 * (hash_mode + 1)
    hops = [path_hex[i : i + size] for i in range(0, len(path_hex), size)]
    return "".join(reversed(hops)), hash_mode


class Radio:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.mc: MeshCore | None = None
        self.lost = asyncio.Event()

    async def connect(self, on_raw_packet: Callable[[bytes], None] | None = None) -> str:
        if self.cfg.connection == "serial":
            coro = MeshCore.create_serial(self.cfg.serial_port, self.cfg.serial_baud)
        else:
            coro = MeshCore.create_tcp(self.cfg.mesh_host, self.cfg.mesh_port)
        self.mc = await asyncio.wait_for(coro, timeout=15)
        if self.mc is None:
            raise RadioError("the node did not answer APP_START")
        self.lost.clear()

        async def on_disconnect(_ev) -> None:
            self.lost.set()

        self.mc.subscribe(EventType.DISCONNECTED, on_disconnect)
        if on_raw_packet:
            async def on_rx(ev) -> None:
                raw = (ev.payload or {}).get("payload")
                if raw:
                    try:
                        on_raw_packet(bytes.fromhex(raw))
                    except Exception:  # noqa: BLE001 – never let a bad packet kill the listener
                        log.debug("Could not handle RX packet", exc_info=True)

            self.mc.subscribe(EventType.RX_LOG_DATA, on_rx)
        await self.mc.commands.get_contacts()
        return (self.mc.self_info or {}).get("name") or "?"

    async def close(self) -> None:
        if self.mc is not None:
            try:
                await self.mc.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self.mc = None

    async def ping(self) -> bool:
        res = await self.mc.commands.send_device_query()
        return res is not None and res.type != EventType.ERROR

    # -- routes we can learn from the node itself --------------------------

    async def firmware_advert_route(self, key: str) -> Route | None:
        """Route from the companion's own table of recently heard adverts (16 entries)."""
        res = await self.mc.commands.get_advert_path(key)
        if res is None or res.type != EventType.ADVERT_PATH or res.payload.get("path_len", -1) < 0:
            return None
        return reverse_route(res.payload["path"], res.payload["path_hash_mode"])

    def contact_route(self, key: str) -> Route | None:
        """Route already stored on the contact (e.g. after the phone app logged in)."""
        c = self.mc.contacts.get(key)
        if not c or c.get("out_path_len", -1) < 0:
            return None
        return c.get("out_path", ""), max(c.get("out_path_hash_mode", 0), 0)

    # -- the owner request -------------------------------------------------

    async def ask_owner(self, key: str, route: Route, max_wait: float, label: str = "") -> OwnerReply | None:
        """Send one owner request along *route*. None = no answer within the wait.

        The wait is the firmware's estimate, kept between MIN_REPLY_TIMEOUT_SECONDS
        and *max_wait*. While waiting, progress is logged every PROGRESS_SECONDS.
        """
        label = label or key[:8]
        mc = self.mc
        contact = mc.contacts.get(key)
        added = contact is None
        original = None
        if added:
            contact = {
                "public_key": key,
                "type": ADV_TYPE_REPEATER,
                "flags": 0,
                "out_path": "",
                "out_path_len": -1,
                "out_path_hash_mode": 0,
                "adv_name": f"auth-{key[:8]}",
                "last_advert": 0,
                "adv_lat": 0.0,
                "adv_lon": 0.0,
            }
            res = await mc.commands.add_contact(contact)
            if res.type == EventType.ERROR:
                raise RadioError(f"could not add a temporary contact: {res.payload}")
            mc.contacts[key] = contact  # so the library builds the reply path from it
        else:
            original = (contact.get("out_path", ""), contact.get("out_path_len", -1), contact.get("out_path_hash_mode", 0))

        try:
            path_hex, mode = route
            res = await mc.commands.change_contact_path(contact, path_hex, path_hash_mode=mode)
            if res.type == EventType.ERROR:
                raise RadioError(f"could not set the route: {res.payload}")

            sent = await mc.commands.req_owner_async(contact)
            if sent is None or sent.type == EventType.ERROR:
                raise RadioError(f"the node refused to send the request: {sent.payload if sent else 'no reply'}")
            if sent.payload.get("type") == 1:  # MSG_SEND_SENT_FLOOD – would be dropped by the repeater
                raise RadioError("the request went out as flood, not direct")
            estimate = sent.payload.get("suggested_timeout", 0) / 800
            timeout = min(max(self.cfg.min_reply_timeout_seconds, estimate), max_wait)
            log.info("%s: request sent, waiting up to %.0f s for an answer", label, timeout)
            started = time.monotonic()
            waiter = asyncio.ensure_future(mc.wait_for_event(
                EventType.BINARY_RESPONSE,
                attribute_filters={"tag": sent.payload["expected_ack"].hex()},
                timeout=timeout,
            ))
            try:
                while True:
                    done, _ = await asyncio.wait({waiter}, timeout=PROGRESS_SECONDS)
                    if done:
                        break
                    if self.lost.is_set():
                        raise RadioError("lost the connection to the companion")
                    log.info("%s: … still waiting (%.0f / %.0f s)", label, time.monotonic() - started, timeout)
            finally:
                waiter.cancel()
            ev = waiter.result()
            elapsed = time.monotonic() - started
            if ev is None:
                log.info("%s: no answer after %.0f s", label, elapsed)
                return None
            log.info("%s: answer after %.1f s", label, elapsed)
            return parse_owner_reply(bytes.fromhex(ev.payload["data"]))
        finally:
            await self._restore(key, contact, added, original)

    async def _restore(self, key: str, contact: dict, added: bool, original) -> None:
        try:
            if added:
                if self.cfg.remove_added_contacts:
                    await self.mc.commands.remove_contact(key)
                    self.mc.contacts.pop(key, None)
            elif original[1] < 0:
                await self.mc.commands.reset_path(key)
                contact.update(out_path="", out_path_len=-1)
            else:
                await self.mc.commands.change_contact_path(contact, original[0], path_hash_mode=max(original[2], 0))
        except Exception as e:  # noqa: BLE001
            log.warning("Could not restore contact %s on the companion: %s", key[:8], e)
