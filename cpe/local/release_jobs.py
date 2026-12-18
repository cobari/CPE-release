"""Release operations shared by desktop and headless library sessions."""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

_LOG = logging.getLogger(__name__)


class ReleaseJobs:
    """Own one active conversion and expose progress independently of library I/O."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._job: dict[str, Any] | None = None
        self._closed = False

    def busy(self) -> bool:
        with self._lock:
            return self._job is not None and self._job["result"] is None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            job = self._job
            if job and job["result"] is None:
                job["control"].cancel.set()
        if job and job["thread"] is not threading.current_thread():
            job["thread"].join(timeout=1)

    def start(
        self,
        run: Callable[[Any], dict[str, Any]],
        *,
        on_done: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Run a release download and import job with progress and cancel."""
        from cpe.local.releases import ReleaseControl

        with self._lock:
            if self._closed:
                return {"error": "release_cancelled"}
            if self._job and self._job["result"] is None:
                return {"error": "release_busy"}
            job_id = "rel_" + uuid.uuid4().hex
            control = ReleaseControl()
            job: dict[str, Any] = {
                "id": job_id,
                "control": control,
                "result": None,
            }
            self._job = job

            def work() -> None:
                answer: dict[str, Any] = {"error": "import_internal"}
                try:
                    try:
                        result = run(control)
                        if not isinstance(result, dict):
                            raise TypeError("release worker returned an invalid result")
                        answer = result
                    except OSError:
                        answer = {"error": "release_write_failed"}
                    except Exception:
                        _LOG.exception("release worker failed")
                    with self._lock:
                        if control.cancel.is_set() and "error" in answer:
                            answer = {"error": "release_cancelled"}
                    # Publish epoch/search invalidation outside the lock before
                    # progress exposes done=True so callers immediately see updates.
                    if on_done is not None:
                        try:
                            on_done(answer)
                        except Exception:
                            _LOG.exception("release job completion callback failed")
                finally:
                    with self._lock:
                        job["result"] = answer

            thread = threading.Thread(target=work, daemon=True)
            job["thread"] = thread
            try:
                thread.start()
            except RuntimeError:
                _LOG.exception("release worker could not start")
                self._job = None
                return {"error": "import_internal"}
            return {"job": job_id}

    def progress(self, job_id: str) -> dict[str, Any]:
        """Return non-blocking release download/import progress and completion state."""
        with self._lock:
            job = self._job
            if not job or job["id"] != job_id:
                return {"error": "release_stale"}
            return {
                **job["control"].snapshot(),
                "done": job["result"] is not None,
                "answer": job["result"],
            }

    def cancel(self, job_id: str) -> bool:
        """Signal cooperative cancellation for an active release download/import."""
        with self._lock:
            job = self._job
            if not job or job["id"] != job_id or job["result"] is not None:
                return False
            job["control"].cancel.set()
            return True


def convert_release(
    source: str,
    folder: str,
    *,
    batch: bool,
    control: Any,
    reload_folder: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """Convert into a validated destination inside the host library operation."""
    from cpe.local.batch import import_directory
    from cpe.local.releases import ReleaseError, import_release

    if batch and not source:
        return {"error": "batch_source_missing"}

    def progress(done: int, total: int, member: str) -> None:
        control.update(
            phase="importing", done_files=done, total_files=total, member=member
        )

    try:
        if control is not None:
            control.update(phase="reading", done_files=0, total_files=0, member="")
        convert = import_directory if batch else import_release
        result = convert(
            Path(source),
            Path(folder),
            checkpoint=control.checkpoint if control is not None else None,
            progress=progress if control is not None else None,
        )
    except ReleaseError as error:
        if batch and error.code == "release_cancelled":
            # Earlier files in the batch may already have been installed.
            reload_folder(folder)
        return {"error": error.code}
    except OSError:
        return {"error": "release_write_failed"}
    library = reload_folder(folder)
    if batch:
        return {"batch": result, "source": source, "library": library}
    return {"imported": result, "library": library}
