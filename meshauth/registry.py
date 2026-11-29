"""The admin list: a CSV file shared with the website that hands out codes.

Columns (header row required, order does not matter):

    public_key   64 hex chars – the repeater's full public key
    admin_code   the code the owner must put in the repeater's owner info
    verified     true/false – set to true by this service once the code is seen

The service also fills in these columns (added automatically if missing):

    node_name     name the repeater reported
    last_checked  ISO timestamp of the last attempt
    last_result   verified | code_missing | no_answer | error: ...
    verified_at   ISO timestamp of when the code was first seen

Any other columns are kept untouched, so the website can store its own data
(e-mail, user ID, ...) in the same file.

Writes are atomic (temp file + rename) and every update re-reads the file
under a lock, so rows the website adds while a check is running are not lost.
A writer on the website side should take the same lock (`<csv>.lock`, flock).
"""
from __future__ import annotations

import csv
import fcntl
import os
import re
import secrets
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

REQUIRED = ("public_key", "admin_code", "verified")
MANAGED = ("node_name", "last_checked", "last_result", "verified_at")
CLAIM_COLUMNS = ("claimed_by", "claimed_id", "claimed_at")
PUBKEY_RE = re.compile(r"^[0-9a-f]{64}$")
# Companion ID used as a user id: the owner's own public key, or at least its first 8 hex chars.
COMPANION_ID_RE = re.compile(r"^[0-9a-f]{8,64}$")

# No 0/O, 1/I/L – easy to read off a screen and type into a node's CLI.
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 5


def new_code(taken: set[str] = frozenset()) -> str:
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        if code not in taken:
            return code


def clean_text(value: str, max_len: int = 40) -> str:
    """One line of user text, safe to put in a CSV that may be opened in a spreadsheet."""
    value = " ".join(value.split())[:max_len]
    return value.lstrip("=+-@\t")


def parse_bool(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "ja", "y", "x")


@dataclass
class Entry:
    public_key: str
    admin_code: str
    verified: bool
    row: int  # 1-based data row, for error messages
    name: str = ""  # node_name from the last answer, if any

    @property
    def short_key(self) -> str:
        return self.public_key[:8]


class RegistryError(Exception):
    pass


class Registry:
    def __init__(self, path: str | os.PathLike):
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def _locked(self):
        with open(self.lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _read(self) -> tuple[list[str], list[dict[str, str]]]:
        if not self.path.exists():
            raise RegistryError(f"{self.path} does not exist")
        with open(self.path, newline="", encoding="utf-8-sig") as f:
            sample = f.read(4096)
            f.seek(0)
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
            except csv.Error:
                dialect = csv.excel
            reader = csv.DictReader(f, dialect=dialect)
            fields = [h.strip() for h in (reader.fieldnames or [])]
            reader.fieldnames = fields
            missing = [c for c in REQUIRED if c not in fields]
            if missing:
                raise RegistryError(f"{self.path}: missing column(s) {', '.join(missing)} – found {fields}")
            rows = [{k: (v or "").strip() for k, v in r.items() if k is not None} for r in reader]
        self._dialect = dialect
        return fields, rows

    def _write(self, fields: list[str], rows: list[dict[str, str]]) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fields, delimiter=getattr(self._dialect, "delimiter", ","))
                writer.writeheader()
                writer.writerows(rows)
            if self.path.exists():
                os.chmod(tmp, self.path.stat().st_mode & 0o777)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def load(self) -> tuple[list[Entry], list[str]]:
        """Return valid entries plus a list of warnings for rows that were skipped."""
        with self._locked():
            _, rows = self._read()
        entries, warnings = [], []
        seen: set[str] = set()
        for i, r in enumerate(rows, start=1):
            key = r.get("public_key", "").lower()
            code = r.get("admin_code", "")
            if not key and not code:
                continue  # blank line
            if not PUBKEY_RE.match(key):
                warnings.append(f"row {i}: public_key must be 64 hex characters, got {key[:20]!r}")
                continue
            if not code:
                warnings.append(f"row {i}: admin_code is empty")
                continue
            if key in seen:
                warnings.append(f"row {i}: {key[:8]} appears more than once – using the first row")
                continue
            seen.add(key)
            entries.append(Entry(key, code, parse_bool(r.get("verified")), i, r.get("node_name", "")))
        return entries, warnings

    def rows(self) -> list[dict[str, str]]:
        """All rows as dicts (for display)."""
        with self._locked():
            return self._read()[1]

    def claim(self, public_key: str, claimed_by: str, claimed_id: str, now: str) -> tuple[str, bool]:
        """Return the code for *public_key*, making one if the node has none.

        Returns (code, existing). A code never changes once it is made: only
        someone with admin access to the node can put it in owner info, so
        handing the same code out again gives nothing away. Asking again only
        fills in the name / companion ID if the row has none yet.
        """
        with self._locked():
            fields, rows = self._read()
            fields += [c for c in MANAGED + CLAIM_COLUMNS if c not in fields]
            for r in rows:
                if r.get("public_key", "").lower() == public_key:
                    row, existing = r, bool(r.get("admin_code"))
                    break
            else:
                row, existing = {"public_key": public_key, "verified": "false"}, False
                rows.append(row)
            changed = not existing
            if not existing:
                row["admin_code"] = new_code({r.get("admin_code", "").upper() for r in rows})
                row["claimed_at"] = now
            for col, value in (("claimed_by", claimed_by), ("claimed_id", claimed_id)):
                if value and not row.get(col):
                    row[col] = value
                    changed = True
            if changed:
                self._write(fields, rows)
            return row["admin_code"], existing

    def update(self, public_key: str, **values: str | bool) -> None:
        """Set columns on the row for *public_key*, re-reading the file first."""
        with self._locked():
            fields, rows = self._read()
            fields += [c for c in MANAGED if c not in fields]
            for r in rows:
                if r.get("public_key", "").lower() == public_key:
                    for k, v in values.items():
                        if k not in fields:
                            fields.append(k)
                        r[k] = ("true" if v else "false") if isinstance(v, bool) else v
                    break
            else:
                return  # row was removed by the website meanwhile – nothing to do
            self._write(fields, rows)
