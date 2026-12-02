import glob
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Body, HTTPException, Query, Response
from fastapi.responses import JSONResponse

from disks import DISKS_DIR
from file_config import NO_AUTO_BACKUP_MARKERS, ensure_agent_owned

# Seconds a backup request waits before answering 202 while the backup keeps
# running; the UI then shows "backup in progress, refresh later": 10s -> 10.
BACKUP_REPLY_WAIT_SECONDS = 10
# Runs profile backups in the background, without a time limit.
backup_executors = {
    kind: ThreadPoolExecutor(max_workers=1)
    for kind in ("agents", "browser", "databases")
}
# Held from a profile backup's start until it finishes.
backup_locks = {
    kind: threading.Lock() for kind in ("agents", "browser", "databases")
}
# A browser backup zip being written is named with this prefix:
# browser-profile.bkup.20261116-134427.zip ->
# .partial-browser-profile.bkup.20261116-134427.zip
PARTIAL_BACKUP_PREFIX = ".partial-"

router = APIRouter()


def new_backup_path(root: str, kind: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return os.path.join(root, f"{kind}.bkup.{stamp}.zip")


def existing_backup_file(name: str) -> str | None:
    path = os.path.join(DISKS_DIR, name)
    if "/" not in name and name.endswith(".zip") and os.path.isfile(path):
        return path
    return None


@router.get("/api/v1/backups")
def recent_backups(
    kind: Literal["agents", "browser", "databases"],
    recent_k: int | None = Query(10, ge=0, le=10),
    response: Response = None,
) -> list[dict]:
    """List backups of `kind` in the worktrees root, newest first.

    Returns array[{name:string, timestamp:string}], with at most 10 backups
    for HTTP requests. Timestamp is the file's modification time in UTC.
    Internal calls pass `recent_k=None` to include all backups for pruning.
    """
    # No agent_update_lock: an agent backup holds it for minutes.
    if response is not None and backup_locks[kind].locked():
        response.status_code = 202
    name = kind if kind == "databases" else f"{kind}-profile"
    pattern = os.path.join(DISKS_DIR, f"{name}.bkup.*.zip")
    backups = sorted(
        (
            path
            for path in glob.glob(pattern) if os.path.isfile(path)
        ),
        reverse=True,
    )
    return [
        {
            "name": os.path.basename(path),
            "timestamp": datetime.fromtimestamp(
                os.path.getmtime(path), tz=timezone.utc,
            ).isoformat(),
        }
        for path in backups[:recent_k]
    ]


def run_backup(
    kind: Literal["agents", "browser", "databases"], backup_func, *args,
):
    if not backup_locks[kind].acquire(blocking=False):
        raise HTTPException(
            status_code=409,
            detail=(
                f"A previous {kind} backup is still running. Check "
                "/worktrees for the new zip later."
            ),
        )

    future = backup_executors[kind].submit(backup_func, *args)
    future.add_done_callback(lambda _: backup_locks[kind].release())

    try:
        # Waits until the backup finishes or the wait time passes, whichever
        # comes first.
        future.result(timeout=BACKUP_REPLY_WAIT_SECONDS)
    except TimeoutError:
        return JSONResponse(status_code=202, content={
            "status": "timeout",
            "detail": (
                f"The {kind} backup is taking longer than expected and is "
                "still running. Check /worktrees for the new zip later."
            ),
        })
    return {"status": "ok"}


@router.get("/api/v1/{kind}/auto-backup")
def get_auto_backup(kind: Literal["agents", "databases"]):
    """Read whether `kind` is backed up every 3 hours.

    Returns status:string, enabled:boolean.
    """
    return {
        "status": "ok",
        "enabled": not os.path.exists(NO_AUTO_BACKUP_MARKERS[kind]),
    }


@router.put("/api/v1/{kind}/auto-backup")
def set_auto_backup(
    kind: Literal["agents", "databases"], enabled: bool = Body(embed=True),
):
    """Turn the 3-hourly backup of `kind` on or off.

    Returns status:string, enabled:boolean.
    """
    if enabled:
        Path(NO_AUTO_BACKUP_MARKERS[kind]).unlink(missing_ok=True)
    else:
        ensure_agent_owned(NO_AUTO_BACKUP_MARKERS[kind])
    return get_auto_backup(kind)


def remove_partial_backups():
    # A kill mid-backup skips the `finally` in _backup_browser_profile, leaving a
    # hidden partial zip that wastes disk space, so we clean up here.
    for partial in glob.glob(os.path.join(DISKS_DIR, PARTIAL_BACKUP_PREFIX + "*")):
        Path(partial).unlink(missing_ok=True)
