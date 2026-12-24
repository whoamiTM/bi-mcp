"""One camera rename at a time, and no name handed out twice.

BI accepts duplicate camera names, and a duplicate wiped another camera's
config on a live install. BI also takes seconds to list a new name, so reading
the camera list is not enough: each rename first records its name on disk,
where the next rename finds it even if this process has died or BI is slow to
answer. Only BI listing the name for that camera releases it. Time passing
does not: a timed-out write may still land. The record is replaced whole, so a
crash or full disk leaves the old one, and it is not in the cache dir, which
cleaners empty.

Covers bi-mcp processes that share a user state dir. Not another OS user or
machine, or a rename made in the BI UI.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import BinaryIO, Iterator

from platformdirs import user_state_dir

from .errors import BiError

LOCK_PATH = Path(user_state_dir("bi-mcp")) / "rename.lock"

# A normal rename holds the lock for about 7s (write + verify polls).
WAIT_S = 30.0

if os.name == "nt":
    import msvcrt

    def _try_lock(f: BinaryIO) -> None:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(f: BinaryIO) -> None:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    # flock, not lockf: it also excludes two threads of the same process.
    def _try_lock(f: BinaryIO) -> None:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(f: BinaryIO) -> None:
        fcntl.flock(f, fcntl.LOCK_UN)


class RenameSlot:
    """Held by the running rename. Call ``claim()`` just before the write."""

    def __init__(self, record: Path) -> None:
        self._record = record

    def claim(self, camera: str, name: str, rows: list) -> None:
        """Record ``name`` for ``camera``, or raise ``BiError`` if an earlier
        rename that BI has not listed yet is in the way. ``rows`` is a fresh
        camlist, read under this lock."""
        try:
            pending = _unlisted(self._read(), rows)
            for e in pending:
                same_camera, same_name = e["camera"] == camera, _key(e["name"]) == _key(name)
                # One camera, two names pending: the first could still land
                # after the second was listed and released.
                if same_camera != same_name:
                    raise BiError(
                        f"bi_set_camera rename refused: an earlier rename of "
                        f"{e['camera']!r} to {e['name']!r} was sent, but Blue Iris "
                        "doesn't list it yet, so it may still land. Nothing was "
                        "sent. Wait a few seconds and retry; if it never appears, "
                        f"send that same rename again. If {e['camera']!r} was "
                        "deleted or renamed in Blue Iris since, check the camera "
                        f"names there, then delete {self._record}."
                    )
            if not any(e["camera"] == camera for e in pending):
                pending.append({"camera": camera, "name": name})
            self._write(pending)
        except OSError as e:
            raise BiError(
                f"bi_set_camera rename refused: cannot record it in {self._record} "
                f"({e}). Nothing was sent."
            ) from e

    def release_listed(self, rows: list) -> None:
        """After the write: drop the claims a fresh camlist shows as landed."""
        # On failure the claim just stays, and the next rename checks it again.
        with contextlib.suppress(BiError, OSError):
            self._write(_unlisted(self._read(), rows))

    def _write(self, claims: list[dict]) -> None:
        new = self._record.with_suffix(".new")
        with open(new, "wb") as f:
            f.write(json.dumps(claims).encode())
            f.flush()
            os.fsync(f.fileno())
        os.replace(new, self._record)

    def _read(self) -> list[dict]:
        try:
            text = self._record.read_bytes()
        except FileNotFoundError:
            return []  # no rename yet
        try:
            return [
                {"camera": str(e["camera"]), "name": str(e["name"])} for e in json.loads(text)
            ]
        except (ValueError, TypeError, KeyError) as e:
            raise BiError(
                f"bi_set_camera rename refused: {self._record} is damaged, so an "
                "earlier rename that hasn't landed can't be ruled out. Nothing was "
                "sent. Check the camera names in Blue Iris, then delete that file."
            ) from e


def _unlisted(claims: list[dict], rows: list) -> list[dict]:
    """The claims whose camera ``rows`` does not show under the claimed name."""
    listed = {
        (row.get("optionValue"), _key(row["optionDisplay"]))
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("optionDisplay"), str)
    }
    return [e for e in claims if (e["camera"], _key(e["name"])) not in listed]


def _key(name: str) -> str:
    return name.strip().casefold()


@contextlib.contextmanager
def rename_lock() -> Iterator[RenameSlot]:
    """Hold the rename lock, or raise ``BiError`` with nothing sent to BI."""
    try:
        LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        f = open(LOCK_PATH, "a+b")
    except OSError as e:
        raise BiError(
            f"bi_set_camera rename refused: cannot open the rename lock file "
            f"{LOCK_PATH} ({e}). Nothing was sent."
        ) from e
    with f:
        deadline = time.monotonic() + WAIT_S
        while True:
            try:
                _try_lock(f)
                break
            except OSError as e:
                if time.monotonic() >= deadline:
                    raise BiError(
                        "bi_set_camera rename refused: another rename still held "
                        f"the lock after {WAIT_S:g}s ({e}). Nothing was sent. "
                        "Retry later."
                    ) from e
                time.sleep(0.1)
        try:
            yield RenameSlot(LOCK_PATH.with_suffix(".json"))
        finally:
            _unlock(f)
