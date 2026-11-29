"""Learn routes to repeaters from the adverts they flood.

A repeater only answers an owner request that arrives with a DIRECT route –
a flooded request is silently dropped. So before asking, we need to know the
chain of repeaters between us and the node.

Every flood advert carries exactly that, in reverse: each repeater it passes
appends its own hash to the packet's path. When the advert reaches us, the
path lists the hops from the node towards us. Reversed hop by hop, it is our
route to the node. A zero-hop advert (empty path) means the node is a direct
neighbour.

The service listens to the companion's RX log all day, keeps the newest path
per public key in a small JSON file, and uses it at night.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import NamedTuple

log = logging.getLogger(__name__)

PAYLOAD_TYPE_ADVERT = 0x04
ROUTE_FLOOD = (0, 1)  # TRANSPORT_FLOOD, FLOOD
DUPLICATE_WINDOW = 120  # seconds
ADVERT_FLAGS_OFFSET = 32 + 4 + 64
ADV_TYPE_REPEATER = 0x02


@dataclass
class HeardPath:
    hops: list[str]   # hop hashes, from the node towards us (as received)
    hash_size: int    # bytes per hop hash (1-3)
    heard_at: float   # unix time
    name: str = ""    # name from the advert

    def route_to_node(self) -> tuple[str, int]:
        """Our out path to the node: hops reversed, as (hex, path_hash_mode)."""
        return "".join(reversed(self.hops)), self.hash_size - 1


class Advert(NamedTuple):
    key: str          # public key, hex
    hops: list[str]   # hop hashes, from the node towards us
    hash_size: int
    name: str


def parse_flood_advert(raw: bytes) -> Advert | None:
    """Return the advert if *raw* is a repeater's flood ADVERT, else None.

    Packet: [header][transport codes:4 if TRANSPORT_*][path_len][path][payload]
    path_len: low 6 bits = hop count, top 2 bits = hash size - 1.
    ADVERT payload: [public key:32][timestamp:4][signature:64][flags:1][...]
    flags: low 4 bits = node type (2 = repeater). Only repeaters answer owner requests.
    After flags, optional by flag bit: 0x10 lat+lon (8), 0x20 feature 1 (2),
    0x40 feature 2 (2), 0x80 name (rest of the payload).
    """
    if len(raw) < 2:
        return None
    header = raw[0]
    route = header & 0x03
    if (header >> 2) & 0x0F != PAYLOAD_TYPE_ADVERT or route not in ROUTE_FLOOD:
        return None
    i = 5 if route == 0 else 1
    if len(raw) <= i:
        return None
    path_len = raw[i]
    i += 1
    hash_size = (path_len >> 6) + 1
    hop_count = path_len & 0x3F
    if hash_size > 3:  # reserved encoding
        return None
    end = i + hop_count * hash_size
    if len(raw) < end + ADVERT_FLAGS_OFFSET + 1:
        return None
    flags = raw[end + ADVERT_FLAGS_OFFSET]
    if flags & 0x0F != ADV_TYPE_REPEATER:
        return None
    hops = [raw[j : j + hash_size].hex() for j in range(i, end, hash_size)]
    name = ""
    if flags & 0x80:
        n = end + ADVERT_FLAGS_OFFSET + 1
        n += 8 * bool(flags & 0x10) + 2 * bool(flags & 0x20) + 2 * bool(flags & 0x40)
        name = raw[n:].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
    return Advert(raw[end : end + 32].hex(), hops, hash_size, name)


def describe_advert(advert: Advert, stored: bool, csv_status: str | None = None) -> str:
    """One line for the log: ★ name key hops [route] [CSV status]."""
    route = ",".join(reversed(advert.hops)) or "direct neighbour"
    mark = "★" if csv_status else " "
    status = f"  [in CSV, {csv_status}]" if csv_status else ""
    note = "" if stored else "  (repeat – kept the shorter or equal route)"
    return f"{mark} {advert.name or '?':<24} {advert.key[:12]}  {len(advert.hops)} hops [{route}]{status}{note}"


class PathCache:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.paths: dict[str, HeardPath] = {}
        self._dirty = False
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.paths = {k: HeardPath(**v) for k, v in data.items()}
        except (ValueError, TypeError) as e:
            log.warning("Ignoring unreadable path cache %s: %s", self.path, e)

    def prune(self, max_age_days: int) -> None:
        cutoff = time.time() - max_age_days * 86400
        stale = [k for k, p in self.paths.items() if p.heard_at < cutoff]
        for k in stale:
            del self.paths[k]
        self._dirty |= bool(stale)

    def save(self) -> None:
        if not self._dirty:
            return
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({k: asdict(v) for k, v in self.paths.items()}, f, indent=1)
        os.replace(tmp, self.path)
        self._dirty = False

    def observe(self, raw: bytes) -> tuple[Advert, bool] | None:
        """Record the path if *raw* is a repeater's flood advert.

        Returns (advert, stored) – stored is False when a shorter route from
        the same burst was kept instead – or None if *raw* is not one.
        """
        advert = parse_flood_advert(raw)
        if advert is None:
            return None
        key, hops, hash_size, _ = advert
        now = time.time()
        old = self.paths.get(key)
        # The same advert often arrives several times via different repeaters.
        # Within one burst, keep the shortest route.
        if old and now - old.heard_at < DUPLICATE_WINDOW and len(old.hops) <= len(hops):
            return advert, False
        self.paths[key] = HeardPath(hops, hash_size, now, advert.name)
        self._dirty = True
        return advert, True

    def get(self, key: str, max_age_days: int) -> HeardPath | None:
        p = self.paths.get(key)
        if p and time.time() - p.heard_at <= max_age_days * 86400:
            return p
        return None
