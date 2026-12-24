"""One run at a time (daily, ingestion, enrichment or scoring), across tabs, reruns and app windows.

The lock is an operating-system lock on a small file beside the daily queue's cursor, so each
database has its own and a crashed or killed app frees it: there is nothing to clean up. Inside
the app it belongs to a thread, and a thread that has ended no longer holds it.
"""
from __future__ import annotations

import contextvars
import fcntl
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import IO

MESSAGE = "A run is already in progress"


@dataclass
class _Held:
    file: IO | None          # None: the file could not be used, so only this app is protected
    owner: threading.Thread
    since: datetime


_mutex = threading.Lock()
_held: _Held | None = None


def lock_path() -> Path:
    from src.enrichment.daily_queue import checkpoint_path
    return checkpoint_path().with_suffix(".lock")


def _drop() -> None:
    global _held
    if _held is not None and _held.file is not None:
        _held.file.close()                                   # closing gives the lock back
    _held = None


def _alive() -> bool:
    """Whether a thread of this app holds the lock; one that ended without release() does not."""
    if _held is not None and not _held.owner.is_alive():
        _drop()
    return _held is not None


def acquire() -> bool:
    """Take the lock for this thread, or return False at once when a run is in progress."""
    global _held
    me = threading.current_thread()
    with _mutex:
        if _alive() and _held.owner is not me:
            return False
        _drop()
        now = datetime.now(timezone.utc)
        try:
            path = lock_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            file = open(path, "a+", encoding="utf-8")
        except OSError:
            file = None
        if file is not None:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                file.truncate(0)
                file.write(now.isoformat())
                file.flush()
            except BlockingIOError:
                file.close()
                return False
            except OSError:
                pass                                         # no lock or no space here: see _Held.file
        _held = _Held(file, me, now)
        return True


def release() -> None:
    """Give the lock back if this thread holds it."""
    with _mutex:
        if _held is not None and _held.owner is threading.current_thread():
            _drop()


@contextmanager
def held():
    """Keep other runs away during the block. It goes ahead even when another run has just started."""
    mine = acquire()
    try:
        yield
    finally:
        if mine:
            release()


def running_since() -> datetime | None:
    """When the current run started, in this app or another window of it; None when nothing runs."""
    with _mutex:
        if _alive():
            return _held.since
        try:
            with open(lock_path(), encoding="utf-8") as file:
                try:
                    fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    return None
                except BlockingIOError:
                    return datetime.fromisoformat(file.read())
        except (OSError, ValueError):
            return None


def still_running(started: datetime) -> bool:
    """Whether a run that began then can be the current one. An older one was cut off."""
    since = running_since()
    if since is not None and not started.microsecond:
        since = since.replace(microsecond=0)                 # run summaries keep whole seconds only
    return since is not None and started >= since


def run_to_the_end(function) -> None:
    """Run ``function`` in a thread of its own, wait for it, and then give the lock back.

    When the page is clicked again, reloaded or closed, Streamlit stops the script's thread at its
    next st call. Without this, a second click would cancel the rest of a daily run.
    """
    from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx
    context, errors = contextvars.copy_context(), []

    def work():
        try:
            context.run(function)
        except BaseException as error:
            errors.append(error)
        finally:
            release()
    worker = threading.Thread(target=work, name="job-run")
    add_script_run_ctx(worker, get_script_run_ctx())
    with _mutex:
        worker.start()
        if _held is not None and _held.owner is threading.current_thread():
            _held.owner = worker
    worker.join()
    if errors:
        raise errors[0]
