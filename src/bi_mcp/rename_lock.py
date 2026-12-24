"""One camera rename at a time, and no name handed out twice.

BI accepts duplicate camera names, and a duplicate wiped another camera's
config on a live install. BI also takes seconds to list a new name, so reading
the camera list is not enough: each rename first records its name on disk,
where the next rename finds it even if this process has died or BI is slow to
answer. The record is replaced whole, so a crash or full disk leaves the old
one, and it is not in the cache dir, which cleaners empty.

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
# How long a recorded name stays taken. BI normally lists it after 2-3s, and a
# write can take 10s to time out.
PENDING_S = 120.0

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

    def claim(self, camera: str, name: str) -> None:
        """Record ``name`` for ``camera``, or raise ``BiError`` if another
        camera was given it recently."""
        now = time.time()
        try:
            recent = [e for e in self._read() if abs(now - e["at"]) < PENDING_S]
            for e in recent:
                if e["camera"] != camera and _key(e["name"]) == _key(name):
                    raise BiError(
                        f"bi_set_camera rename refused: {name!r} was sent as the new "
                        f"name of {e['camera']!r} less than {PENDING_S:g}s ago. "
                        "Nothing was sent."
                    )
            recent.append({"camera": camera, "name": name, "at": now})
            new = self._record.with_suffix(".new")
            new.write_text(json.dumps(recent), encoding="utf-8")
            os.replace(new, self._record)
        except OSError as e:
            raise BiError(
                f"bi_set_camera rename refused: cannot record it in {self._record} "
                f"({e}). Nothing was sent."
            ) from e

    def _read(self) -> list[dict]:
        try:
            text = self._record.read_bytes()
        except FileNotFoundError:
            return []  # no rename yet
        try:
            return [
                {"camera": str(e["camera"]), "name": str(e["name"]), "at": float(e["at"])}
                for e in json.loads(text)
            ]
        except (ValueError, TypeError, KeyError) as e:
            # Damaged. A rename may be in flight, so wait it out.
            if abs(time.time() - self._record.stat().st_mtime) < PENDING_S:
                raise BiError(
                    f"bi_set_camera rename refused: {self._record} is unreadable, so a "
                    f"recent rename can't be ruled out. Nothing was sent. Retry in "
                    f"{PENDING_S:g}s."
                ) from e
            return []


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
