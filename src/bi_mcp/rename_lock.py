"""One camera rename at a time, across every bi-mcp process on this machine.

BI accepts duplicate camera names, and a duplicate wiped another camera's
config on a live install. The collision check only works if no other rename
lands between reading the camera list and BI showing the new name, so a rename
holds this lock from before that read until the name has had time to appear.

Does not cover bi-mcp on another machine, or a rename made in the BI UI.
"""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path
from typing import BinaryIO, Iterator

from platformdirs import user_cache_dir

from .errors import BiError

LOCK_PATH = Path(user_cache_dir("bi-mcp")) / "rename.lock"

# A normal rename holds the lock for about 7s (write + verify polls).
WAIT_S = 30.0
# A new name takes ~2-3s to reach camlist (BI 5.9.9.71); hold for twice that.
SETTLE_S = 6.0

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
    """Held by the running rename. Call ``write_done()`` when the write
    call ends, even if it raised: a timed-out write may land at the very end."""

    def __init__(self) -> None:
        self._write_done_at: float | None = None

    def write_done(self) -> None:
        self._write_done_at = time.monotonic()

    def settle(self) -> None:
        """Wait until a write that was sent, even one that errored, is visible."""
        if self._write_done_at is None:
            return
        remaining = SETTLE_S - (time.monotonic() - self._write_done_at)
        if remaining > 0:
            time.sleep(remaining)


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
        slot = RenameSlot()
        try:
            yield slot
        finally:
            try:
                slot.settle()
            finally:
                _unlock(f)
