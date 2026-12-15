"""Guard the multi-connection v2.1 SQLite bootstrap across local openers."""
from __future__ import annotations

import fcntl
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def schema_bootstrap(path: Path, *, timeout: float = 30.0) -> Iterator[None]:
    """Serialize WAL setup and check-then-alter operations before migration.

    Store constructors can switch connections and execute scripts that commit
    implicitly. A SQLite transaction therefore cannot cover the entire setup.
    Never unlink the sidecar: waiters must contend on the same inode. Closing
    the handle releases its lock even after an exception or process crash.
    """
    target = Path(path).resolve()
    lock = target.with_name(f".{target.name}.schema.lock")
    deadline = time.monotonic() + timeout
    with lock.open("ab") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"timed out waiting for schema setup of {target.name}") from None
                time.sleep(0.025)
        yield
