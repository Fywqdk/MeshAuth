"""Configuration loaded from environment variables / .env file."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time

from dotenv import load_dotenv

load_dotenv()


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        raise SystemExit(f"{name}: {value!r} must be a whole number")


def parse_window(value: str) -> tuple[time, time]:
    """Parse "02:00-05:00" into (02:00, 05:00). The window may cross midnight."""
    try:
        start, end = (time.fromisoformat(part.strip()) for part in value.split("-"))
    except ValueError:
        raise SystemExit(f"CHECK_WINDOW: {value!r} must look like 02:00-05:00")
    return start, end


@dataclass
class Config:
    # How to reach the companion node: "tcp" (e.g. meshcomod on port 5000) or "serial"
    connection: str = field(default_factory=lambda: os.getenv("MESH_CONNECTION", "tcp").strip().lower())
    mesh_host: str = field(default_factory=lambda: os.getenv("MESH_HOST", ""))
    mesh_port: int = field(default_factory=lambda: _int("MESH_PORT", 5000))
    serial_port: str = field(default_factory=lambda: os.getenv("MESH_SERIAL_PORT", "/dev/ttyUSB0"))
    serial_baud: int = field(default_factory=lambda: _int("MESH_SERIAL_BAUD", 115200))

    # Files
    admins_csv: str = field(default_factory=lambda: os.getenv("ADMINS_CSV", "admins.csv"))
    path_cache: str = field(default_factory=lambda: os.getenv("PATH_CACHE", "path_cache.json"))
    # Unix socket the running service listens on for commands (ask, check-now, ...).
    # Default: meshauth.sock next to the CSV, so host and container share it via ./data.
    control_socket: str = field(default_factory=lambda: os.getenv("CONTROL_SOCKET", ""))

    # When to check (local time). Outside the window the service only listens for adverts.
    check_window: tuple[time, time] = field(default_factory=lambda: parse_window(os.getenv("CHECK_WINDOW", "02:00-05:00")))
    # Pause between two owner requests, to keep the mesh quiet
    request_spacing_seconds: int = field(default_factory=lambda: _int("REQUEST_SPACING_SECONDS", 30))
    # Minimum seconds to wait for each answer (the firmware's estimate is used if it is longer)
    min_reply_timeout_seconds: int = field(default_factory=lambda: _int("MIN_REPLY_TIMEOUT_SECONDS", 10))
    # …but never longer than this per request (the estimate grows with hop count)
    max_reply_timeout_seconds: int = field(default_factory=lambda: _int("MAX_REPLY_TIMEOUT_SECONDS", 60))
    # Give up on a node and move on after this many seconds in total (all attempts and pauses)
    node_timeout_seconds: int = field(default_factory=lambda: _int("NODE_TIMEOUT_SECONDS", 120))
    # At most this many requests per node per night (one per known route)
    max_attempts_per_node: int = field(default_factory=lambda: _int("MAX_ATTEMPTS_PER_NODE", 3))
    # Routes learned from adverts older than this are not used
    path_max_age_days: int = field(default_factory=lambda: _int("PATH_MAX_AGE_DAYS", 14))
    # Also re-check nodes that are already verified (true) – otherwise they are skipped
    recheck_verified: bool = field(default_factory=lambda: _bool("RECHECK_VERIFIED"))
    # Remove contacts the service had to add to the companion node, once checked
    remove_added_contacts: bool = field(default_factory=lambda: _bool("REMOVE_ADDED_CONTACTS", True))

    # Web interface (node list, code generator, live status). No login – keep it on the LAN.
    web_enabled: bool = field(default_factory=lambda: _bool("WEB_ENABLED", True))
    web_host: str = field(default_factory=lambda: os.getenv("WEB_HOST", "0.0.0.0"))
    web_port: int = field(default_factory=lambda: _int("WEB_PORT", 8080))

    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO"))

    def __post_init__(self) -> None:
        if not self.control_socket:
            self.control_socket = os.path.join(os.path.dirname(self.admins_csv) or ".", "meshauth.sock")

    def validate(self) -> None:
        if self.connection not in ("tcp", "serial"):
            raise SystemExit("MESH_CONNECTION must be tcp or serial")
        if self.connection == "tcp" and not self.mesh_host:
            raise SystemExit("MESH_HOST (the node's IP) must be set in .env when MESH_CONNECTION=tcp")
        if self.max_reply_timeout_seconds < self.min_reply_timeout_seconds:
            raise SystemExit("MAX_REPLY_TIMEOUT_SECONDS must be at least MIN_REPLY_TIMEOUT_SECONDS")
        if self.max_attempts_per_node < 1:
            raise SystemExit("MAX_ATTEMPTS_PER_NODE must be at least 1")
