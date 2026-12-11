import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException

from docker_utils import restart_docker_service
from file_config import ensure_agent_owned

# JuiceFS
JFS_MNT = os.environ["JFS_MNT"]
INIT_DISK_NAME = os.environ["INIT_DISK_NAME"]
TUTORIAL_GIT_REPO = os.environ["TUTORIAL_GIT_REPO"]
DISKS_DIR = os.path.join(JFS_MNT, os.environ["DISKS_FOLDER_NAME"])
BIRTH_DIR = DISKS_DIR + ".birth"
JFS_MOUNT_CONTAINER = os.environ["JFS_MOUNT_CONTAINER"]
JFS_REDIS_CONTAINER = os.environ["JFS_REDIS_CONTAINER"]
HOST_CONFIG_DIR = "/host_config"
JFS_FREE_SPACE_RATIO = float(os.environ["JFS_FREE_SPACE_RATIO"])

# Unicode letters, numbers, underscores, spaces, and hyphens.
VALID_NAME_REGEX = re.compile(r"^[\w -]+$")

# Rsync
RSYNC_SECRETS_FILE = os.environ["RSYNC_SECRETS_FILE"]

usage_bytes = {}
usage_lock = threading.Lock()
disk_accesses = {}
disk_access_lock = threading.Lock()
last_usage_refresh_complete_timestamps = {}
last_usage_refresh_lock = threading.Lock()

longrun_process = None

JFS_INFO_TIMEOUT_SECONDS = 10
JFS_MAX_WRITE_BYTES = 64 * 1024 * 1024
USAGE_REFRESH_POLL_SECONDS = 2
USAGE_REFRESH_TIMESTAMP_EPSILON = 2

router = APIRouter()


def _get_disk_usage(disk):
    disk_path = os.path.join(DISKS_DIR, disk)
    try:
        inode = str(os.stat(disk_path).st_ino)
    except OSError:
        return None

    cmd = [
        "docker",
        "exec",
        "-w",
        JFS_MNT,
        JFS_MOUNT_CONTAINER,
        "juicefs",
        "info",
        "--recursive",
        "--inode",
        inode,
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=JFS_INFO_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None

    if res.returncode == 0:
        match = re.search(r"size:\s+.*?\(\s*(\d+)\s+Bytes\)", res.stdout)
        if match:
            return int(match.group(1))

    return None


def is_valid_disk_name(name: str) -> bool:
    if len(name) < 1 or len(name) > 20:
        return False
    return bool(VALID_NAME_REGEX.match(name))


def check_jfs_mounted() -> bool:
    try:
        with open("/proc/mounts", "r") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3:
                    mount_point = parts[1]
                    fstype = parts[2]
                    if (mount_point == JFS_MNT) and ("juicefs" in fstype):
                        return True
    except Exception:
        pass
    return False


def monitor_disk_usage(shutdown_event):
    while not shutdown_event.is_set():
        try:
            with disk_access_lock:
                accesses = dict(disk_accesses)

            for disk, accessed_at in accesses.items():
                if shutdown_event.is_set():
                    break

                try:
                    accessed_ts = datetime.fromisoformat(accessed_at).timestamp()
                except ValueError:
                    continue

                with last_usage_refresh_lock:
                    last_complete_ts = last_usage_refresh_complete_timestamps.get(disk, 0)
                    if accessed_ts <= last_complete_ts + USAGE_REFRESH_TIMESTAMP_EPSILON:
                        continue

                # This JuiceFS metadata scan can itself emit accesslog events;
                # record completion below so those events do not self-trigger forever.
                if (usage_bytes_val := _get_disk_usage(disk)) is not None:
                    with usage_lock:
                        usage_bytes[disk] = usage_bytes_val
                with last_usage_refresh_lock:
                    last_usage_refresh_complete_timestamps[disk] = time.time()

            for _ in range(USAGE_REFRESH_POLL_SECONDS):
                if shutdown_event.is_set():
                    break
                time.sleep(1)

        except Exception:
            time.sleep(30)


def monitor_disk_activity(shutdown_event):
    global longrun_process
    disks_inode = None
    while not disks_inode and not shutdown_event.is_set():
        try:
            cmd = ["docker", "exec", JFS_MOUNT_CONTAINER, "stat", "-c", "%i", DISKS_DIR]
            res = subprocess.run(cmd, capture_output=True, text=True, check=True)
            disks_inode = res.stdout.strip()
            if not disks_inode.isdigit():
                disks_inode = None
                time.sleep(2)
        except Exception:
            time.sleep(2)

    lookup_pattern = re.compile(rf"lookup \({disks_inode},([^)]+)\)")
    accesslog_path = os.path.join(JFS_MNT, ".accesslog")

    while not shutdown_event.is_set():
        try:
            cmd = ["docker", "exec", JFS_MOUNT_CONTAINER, "cat", accesslog_path]
            longrun_process = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, text=True, errors="replace"
            )
            for line in longrun_process.stdout:  # forever streaming here
                if "lookup" in line:
                    match = lookup_pattern.search(line)
                    if match:
                        disk_name = match.group(1)
                        timestamp = datetime.fromtimestamp(
                            time.time(), tz=timezone.utc
                        ).isoformat()
                        if is_valid_disk_name(disk_name):
                            with disk_access_lock:
                                disk_accesses[disk_name] = timestamp
        except Exception:
            pass
        finally:
            if longrun_process and longrun_process.poll() is None:
                longrun_process.terminate()
        time.sleep(2)


def stop_disk_activity():
    if longrun_process and longrun_process.poll() is None:
        longrun_process.terminate()


@router.get("/api/v1/disks")
def list_disks():
    """List worktrees: status:string, capacity_bytes:integer, free_bytes:integer,
    system_bytes:integer, root_files_bytes:integer, disks:array.

    Each worktree has name:string, created_at:string, last_accessed_at:string,
    usage_bytes:integer.
    503: storage is not mounted.
    """
    if not check_jfs_mounted():
        raise HTTPException(status_code=503, detail="JFS mount point not found!")

    with disk_access_lock:
        accesses = dict(disk_accesses)

    with usage_lock:
        usages = dict(usage_bytes)

    disks = []
    root_files_bytes = 0
    for item in os.listdir(DISKS_DIR):
        full_path = os.path.join(DISKS_DIR, item)
        if os.path.isdir(full_path) and is_valid_disk_name(item):
            birth_marker = os.path.join(BIRTH_DIR, item)
            if os.path.exists(birth_marker):
                birth_timestamp = os.path.getmtime(birth_marker)
            else:
                birth_timestamp = os.path.getctime(full_path)

            disk_info = {
                "name": item,
                "created_at": datetime.fromtimestamp(
                    birth_timestamp, tz=timezone.utc
                ).isoformat(),
                "usage_bytes": usages.get(item, 0),
            }
            if item in accesses:
                disk_info["last_accessed_at"] = accesses[item]
            else:
                disk_info["last_accessed_at"] = disk_info["created_at"]
            disks.append(disk_info)
        elif os.path.isfile(full_path):
            root_files_bytes += os.path.getsize(full_path)

    try:
        capacity_bytes, _, free_bytes = shutil.disk_usage(DISKS_DIR)
        # JuiceFS rejects a write that does not fit as a whole, so hide the last
        # piece of space: the usage bar shows 100% before any write can fail.
        capacity_bytes -= JFS_MAX_WRITE_BYTES
        free_bytes = max(0, free_bytes - JFS_MAX_WRITE_BYTES)
        # Worktrees share the system space, and JuiceFS stops writing when
        # less than JFS_FREE_SPACE_RATIO of it is free.
        system_bytes, _, system_free_bytes = shutil.disk_usage(HOST_CONFIG_DIR)
        system_free_bytes -= int(JFS_FREE_SPACE_RATIO * system_bytes)
        system_free_bytes = max(0, system_free_bytes)
    except OSError:
        capacity_bytes = free_bytes = system_free_bytes = 0

    return {
        "status": "ready",
        "capacity_bytes": capacity_bytes,
        "free_bytes": min(free_bytes, system_free_bytes),
        "system_bytes": max(0, free_bytes - system_free_bytes),
        "root_files_bytes": root_files_bytes,
        "disks": disks
    }


@router.post("/api/v1/disk/{name}")
def create_disk(name: str):
    """Create a worktree. Returns status:string, name:string.

    400: invalid name (1-20 letters, digits, _, space or -).
    409: worktree already exists.
    """
    if not is_valid_disk_name(name):
        raise HTTPException(status_code=400, detail="Invalid disk name.")

    full_path = os.path.join(DISKS_DIR, name)
    birth_marker = os.path.join(BIRTH_DIR, name)
    if os.path.exists(full_path):
        raise HTTPException(status_code=409, detail="Disk exists")

    try:
        open(birth_marker, "a").close()
        os.makedirs(full_path)
        ensure_agent_owned(full_path)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "ok", "name": name}


@router.post("/api/v1/clone/{old}/{new}")
def clone_disk(old: str, new: str):
    """Clone worktree old to new. Returns status:string, old:string, new:string.

    400: invalid name. 404: old does not exist. 409: new already exists.
    500: clone failed.
    """
    if not is_valid_disk_name(old) or not is_valid_disk_name(new):
        raise HTTPException(status_code=400, detail="Invalid disk name.")

    old_path = os.path.join(DISKS_DIR, old)
    new_path = os.path.join(DISKS_DIR, new)

    if not os.path.exists(old_path):
        raise HTTPException(status_code=404, detail="Source disk does not exist")
    if os.path.exists(new_path):
        raise HTTPException(status_code=409, detail="Disk exists")

    try:
        # Run juicefs clone
        cmd_clone = [
            "docker",
            "exec",
            JFS_MOUNT_CONTAINER,
            "juicefs",
            "clone",
            "-p",
            old_path,
            new_path,
        ]
        # blocking, but juicefs clone command is fast, metadata-only operation.
        res_clone = subprocess.run(
            cmd_clone, capture_output=True, text=True, check=True
        )

        birth_marker = os.path.join(BIRTH_DIR, new)
        open(birth_marker, "a").close()
        ensure_agent_owned(new_path, recursive=False)

    except subprocess.CalledProcessError as e:
        raise HTTPException(status_code=500, detail=f"Clone failed: {e.stderr}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "ok", "old": old, "new": new}


@router.post("/api/v1/rename/{old}/{new}")
def rename_disk(old: str, new: str):
    """Rename worktree old to new. Returns status:string, old:string, new:string.

    400: invalid name. 404: old does not exist. 409: new already exists.
    """
    if not is_valid_disk_name(old) or not is_valid_disk_name(new):
        raise HTTPException(status_code=400, detail="Invalid disk name.")

    old_path = os.path.join(DISKS_DIR, old)
    new_path = os.path.join(DISKS_DIR, new)

    if not os.path.exists(old_path):
        raise HTTPException(status_code=404, detail="Source disk does not exist")
    if os.path.exists(new_path):
        raise HTTPException(status_code=409, detail="Name exists")

    try:
        os.rename(old_path, new_path)

        old_birth_marker = os.path.join(BIRTH_DIR, old)
        new_birth_marker = os.path.join(BIRTH_DIR, new)
        if os.path.exists(old_birth_marker):
            os.rename(old_birth_marker, new_birth_marker)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "ok", "old": old, "new": new}


@router.delete("/api/v1/disk/{name}")
def delete_disk(name: str):
    """Delete a worktree. Returns status:string, deleted:string.

    Contents are removed in the background.
    400: invalid name. 404: worktree does not exist.
    """
    if not is_valid_disk_name(name):
        raise HTTPException(status_code=400, detail="Invalid disk name.")

    target_path = os.path.join(DISKS_DIR, name)
    if not os.path.exists(target_path):
        raise HTTPException(status_code=404, detail="Disk does not exist.")

    try:
        tmp_path = os.path.join(DISKS_DIR, f".deleting_{uuid.uuid4().hex}")
        os.rename(target_path, tmp_path)
        subprocess.Popen(["rm", "-rf", tmp_path])  # non-blocking
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "ok", "deleted": name}


@router.get("/api/v1/rsync/token")
def get_rsync_token():
    """Read the sync token. Returns status:string, token:string.

    404: token not found.
    """
    if not os.path.exists(RSYNC_SECRETS_FILE):
        raise HTTPException(status_code=404, detail="Secrets file not found.")

    try:
        with open(RSYNC_SECRETS_FILE, "r") as f:
            for line in f:
                if line.startswith("rsync:"):
                    return {"status": "ok", "token": line.strip().split(":", 1)[1]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    raise HTTPException(status_code=404, detail="rsync token not found in file.")


@router.post("/api/v1/rsync/token")
def rotate_rsync_token():
    """Rotate the sync token and restart WebDAV and file API services.

    Returns status:string, token:string.
    500: rotation or restart failed.
    """
    new_token = secrets.token_hex(16)
    try:
        with open(RSYNC_SECRETS_FILE, "r") as f:
            content = f.read()
        old_token = get_rsync_token()["token"]
        content = content.replace(f"rsync:{old_token}", f"rsync:{new_token}")

        tmp_file = RSYNC_SECRETS_FILE + ".tmp"
        with open(tmp_file, "w") as f:
            f.write(content)
        os.chmod(tmp_file, 0o600)
        os.rename(tmp_file, RSYNC_SECRETS_FILE)

        # Rsync does not restart Hermes runtime, so we allow console UI
        # to call this API directly without relaying via rq workers.
        restart_docker_service("webdav")
        restart_docker_service("file_api")

        return {"status": "ok", "token": new_token}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def init_disks():
    os.makedirs(DISKS_DIR, exist_ok=True)
    os.makedirs(BIRTH_DIR, exist_ok=True)
    ensure_agent_owned(DISKS_DIR)

    if not os.path.exists(os.path.join(DISKS_DIR, INIT_DISK_NAME)):
        create_disk(INIT_DISK_NAME)


def init_tutorial_disk(locale):
    if not locale:
        return

    tmp_path = os.path.join(DISKS_DIR, "tutorial_tmp")
    try:
        subprocess.run(
            [
                "git", "clone", "-b", "deploy", "--depth", "1",
                "--filter=blob:none", "--no-checkout", TUTORIAL_GIT_REPO, tmp_path,
            ],
            check=True,
        )
        subprocess.run(
            ["git", "sparse-checkout", "set", "--cone", "--", locale],
            cwd=tmp_path,
            check=True,
        )
        subprocess.run(["git", "checkout", "deploy"], cwd=tmp_path, check=True)

        translate_file = os.path.join(tmp_path, "translate.json")
        with open(translate_file, "r") as f:
            translations = json.load(f)

        # Make idempotent: clean up any other existing tutorial disks
        for name in translations.values():
            p = os.path.join(DISKS_DIR, name)
            shutil.rmtree(p, ignore_errors=True)

        # Now, re-generate the tutorial
        disk_name = translations[locale]
        create_disk(disk_name)

        locale_src = os.path.join(tmp_path, locale)
        tutorial_dst = os.path.join(DISKS_DIR, disk_name)
        for item in os.listdir(locale_src):
            shutil.move(
                os.path.join(locale_src, item),
                os.path.join(tutorial_dst, item)
            )
        ensure_agent_owned(tutorial_dst, recursive=True)

    except Exception as e:
        print(f"Failed to clone tutorial: {e}")
    finally:
        shutil.rmtree(tmp_path, ignore_errors=True)
