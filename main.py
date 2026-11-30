import os
import random
import re
import uuid
import subprocess
import uvicorn
import secrets
import threading
import time
import traceback
import json
import shutil
import glob
import urllib.request
import urllib.error
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Literal
from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

import psycopg
from psycopg import sql

import reverse_tunnel
from docker_utils import (
    docker_containers,
    docker_service_exec,
    get_env_image,
    is_docker_service_stopped,
    recover_stopped_docker_services_on_reboot,
    restart_docker_service,
    restart_supervisor_program,
)
from file_config import (
    ensure_agent_owned,
    PROFILE_NAME_REGEX,
    HERMES_PROFILES_DIR,
    HERMES_PROFILE_STAGING_DIR,
    NO_AUTO_BACKUP_MARKERS,
    cleanup_staged_profiles,
    clear_profile_remnants,
    clear_profile_tombstones,
    reload_profile_configs,
    get_configured_connectors,
    update_connector_IMs,
    get_configured_passwords,
    update_password_managers,
    get_browser_egress,
    set_browser_egress,
    get_hermes_persona_prompt,
    update_hermes_persona_prompt,
    update_hermes_timezone,
    get_hermes_timezone,
    get_hermes_agents,
    set_hermes_agent,
    write_profile_api_server_key,
    provision_callback_completed,
    PROVISION_CALLBACK_MARKER,
)

# Database Configuration
DB_HOST = os.environ.get("DB_HOST")
DB_PORT = os.environ.get("DB_PORT")
DB_USER = os.environ.get("DB_USER")
DB_PASSWORD = os.environ.get("DB_PASSWORD")
DB_NAME = os.environ.get("DB_NAME")
MAX_USER_DATABASES = int(os.environ.get("MAX_USER_DATABASES", "2"))

# Guacamole's scoped database, created and migrated here on startup.
GUACAMOLE_DB_NAME = os.environ["GUACAMOLE_DB_NAME"]
GUACAMOLE_DB_USER = os.environ["GUACAMOLE_DB_USER"]
GUACAMOLE_DB_PASSWORD = os.environ["GUACAMOLE_DB_PASSWORD"]


def _get_db_connection(autocommit=False):
    return psycopg.connect(
        host=DB_HOST,
        port=DB_PORT,
        user=DB_USER,
        password=DB_PASSWORD,
        dbname=DB_NAME,
        autocommit=autocommit
    )


def _create_scoped_db(db_name, username, password):
    """Create a role and a database it owns. Idempotent."""
    with _get_db_connection(autocommit=True) as conn:
        if not conn.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (username,)
        ).fetchone():
            conn.execute(
                sql.SQL("CREATE USER {} WITH PASSWORD {}").format(
                    sql.Identifier(username), sql.Literal(password)
                )
            )
        if not conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (db_name,)
        ).fetchone():
            conn.execute(
                sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(db_name), sql.Identifier(username)
                )
            )
        conn.execute(
            sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(
                sql.Identifier(db_name)
            )
        )


def _init_db():
    try:
        with _get_db_connection(autocommit=True) as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS "CustomDatabase" (
                    id SERIAL PRIMARY KEY,
                    username TEXT NOT NULL,
                    db_name TEXT NOT NULL,
                    password TEXT NOT NULL,
                    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                )
            ''')
    except Exception as e:
        print(f"Failed to initialize database table: {e}")

    _create_scoped_db(GUACAMOLE_DB_NAME, GUACAMOLE_DB_USER, GUACAMOLE_DB_PASSWORD)
    with psycopg.connect(
        host=DB_HOST, port=DB_PORT,
        user=GUACAMOLE_DB_USER, password=GUACAMOLE_DB_PASSWORD,
        dbname=GUACAMOLE_DB_NAME, autocommit=True,
    ) as conn:
        if not conn.execute(
            "SELECT to_regclass('public.guacamole_user')"
        ).fetchone()[0]:
            schema = subprocess.run(
                ["sh", "/opt/guacamole/bin/initdb.sh", "--postgresql"],
                capture_output=True, text=True, check=True,
            ).stdout
            conn.execute(schema)


# JuiceFS
JFS_MNT = os.environ["JFS_MNT"]
INIT_DISK_NAME = os.environ["INIT_DISK_NAME"]
TUTORIAL_GIT_REPO = os.environ["TUTORIAL_GIT_REPO"]
DISKS_DIR = os.path.join(JFS_MNT, os.environ["DISKS_FOLDER_NAME"])
BIRTH_DIR = DISKS_DIR + ".birth"
JFS_MOUNT_CONTAINER = os.environ["JFS_MOUNT_CONTAINER"]
JFS_REDIS_CONTAINER = os.environ["JFS_REDIS_CONTAINER"]

# Unicode letters, numbers, underscores, spaces, and hyphens.
VALID_NAME_REGEX = re.compile(r"^[\w -]+$")
MAX_SANDBOX_AGENTS = int(os.environ["MAX_SANDBOX_AGENTS"])

# Rsync
RSYNC_SECRETS_FILE = os.environ["RSYNC_SECRETS_FILE"]

# Browser
BROWSER_HOST = os.environ.get("BROWSER_HOST", "web_browser")
BROWSER_PORT = os.environ.get("BROWSER_PORT", "9223")
BROWSER_CDP_URL = f"http://{BROWSER_HOST}:{BROWSER_PORT}"
BROWSER_UI_API_BASE_URL = os.environ.get("BROWSER_UI_API_BASE_URL").rstrip("/")
MAX_FAVICONS = int(os.environ.get("MAX_FAVICONS", "6"))
BROWSER_EGRESS_WG_IP = os.environ.get("BROWSER_EGRESS_WG_IP", "")
BROWSER_PROFILE_DIR = os.environ["BROWSER_PROFILE_DIR"]

# Event service
EVENT_API_BASE_URL = os.environ.get("EVENT_API_BASE_URL").rstrip("/")
EVENT_API_TIMEOUT_SECONDS = int(os.environ.get("EVENT_API_TIMEOUT_SECONDS", "2"))

# Search engine
SEARCH_ENGINE_URL = os.environ["SEARCH_ENGINE_URL"].rstrip("/")

usage_bytes = {}
usage_lock = threading.Lock()
disk_accesses = {}
disk_access_lock = threading.Lock()
last_usage_refresh_complete_timestamps = {}
last_usage_refresh_lock = threading.Lock()
shutdown_event = threading.Event()
longrun_process = None

# Records whether the provision callback failed in the current process and why.
provision_callback_error = None
# The initial backup restore and provision callback, while it runs.
ready_loopback_thread = None
search_status = None

# Seconds between scheduled agent profile backups: 3h -> 10800.
HERMES_PROFILES_AUTO_BACKUP_INTERVAL_SECONDS = 3 * 3600
# Newest agent profile backup zips kept; older ones are deleted.
HERMES_PROFILES_BACKUP_RETENTION = 3
# Chat sessions inactive this many days are left out of an agent profile
# backup zip: 90 -> a session idle since 100 days ago is not in the zip. The
# agents' own state.db keeps them.
HERMES_PROFILES_BACKUP_SESSION_DAYS = 90
DATABASES_AUTO_BACKUP_INTERVAL_SECONDS = 3 * 3600
DATABASES_BACKUP_RETENTION = 1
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

JFS_INFO_TIMEOUT_SECONDS = 10
USAGE_REFRESH_POLL_SECONDS = 2
USAGE_REFRESH_TIMESTAMP_EPSILON = 2

# The core supervisor owns hermes-gateway. Its config is outside supervisorctl's
# default search paths and its socket is root-only, so restarts must pass -c and
# run as the image's default user (root).
SANDBOX_CORE_SUPERVISOR_CONF = "/etc/supervisor/core-supervisord.conf"
HERMES_GATEWAY_PROGRAM = "hermes-gateway"


########################################
# Below are internal utility functions
########################################
def _get_provision_callback_status():
    if provision_callback_error:
        return {"status": "error", "detail": provision_callback_error}
    # The agents backup zip carries the completion marker, so it shows up
    # mid-restore; the thread tells whether the restore is still running.
    if ready_loopback_thread and ready_loopback_thread.is_alive():
        return {"status": "in_progress"}
    if provision_callback_completed():
        # so this may be a rebooted state
        return {"status": "completed"}
    return {"status": "in_progress"}


# IMPORTANT: Public HighClaws control-plane APIs are behind Cloudflare, which
# rejects urllib's default ``Python-urllib/*`` User-Agent with HTTP 403. All new
# requests to those APIs must use this helper instead of calling urlopen
# directly. Internal Docker-network and localhost requests do not need it.
def _open_control_plane_request(req: urllib.request.Request, timeout: int = 12):
    req.add_header("User-Agent", "curl/8.2.1")
    req.add_header("Accept", "application/json")
    return urllib.request.urlopen(req, timeout=timeout)


def _new_backup_path(root: str, kind: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return os.path.join(root, f"{kind}.bkup.{stamp}.zip")


def _existing_backup_file(name: str) -> str | None:
    path = os.path.join(DISKS_DIR, name)
    if "/" not in name and name.endswith(".zip") and os.path.isfile(path):
        return path
    return None


def _backup_agent_profiles():
    with _agent_update_lock:
        # No need to stop the gateway: `hermes backup` only reads the agents'
        # data, and it reads each SQLite db with sqlite3.backup(), which gives
        # a clean copy even while the agents write to it.
        output = _new_backup_path("/worktrees", "agents-profile")
        try:
            docker_service_exec(
                "sandbox_env", "hermes", "backup",
                "--prune-older-than", str(HERMES_PROFILES_BACKUP_SESSION_DAYS),
                "-o", output,
                user="agent",
            )
        except subprocess.CalledProcessError:
            # A failed `hermes backup` may still write an incomplete zip under
            # the normal name; drop it so it never rotates out a good zip.
            Path(DISKS_DIR, os.path.basename(output)).unlink(missing_ok=True)
            raise

        # We don't commit any delete if any backup is failed.
        for backup in recent_backups(
            "agents", recent_k=None,
        )[HERMES_PROFILES_BACKUP_RETENTION:]:
            os.remove(os.path.join(DISKS_DIR, backup["name"]))


def _backup_databases():
    with _get_db_connection() as conn:
        rows = conn.execute(
            'SELECT db_name, username, password FROM "CustomDatabase" ORDER BY id'
        ).fetchall()
    if not rows:
        return

    backup = _new_backup_path(DISKS_DIR, "databases")
    partial_path = os.path.join(
        DISKS_DIR, PARTIAL_BACKUP_PREFIX + os.path.basename(backup),
    )
    container = docker_containers("db")[0]
    try:
        with zipfile.ZipFile(partial_path, "w") as zf:
            zf.writestr("manifest.json", json.dumps([
                {"db_name": db_name, "username": username, "password": password}
                for db_name, username, password in rows
            ], indent=2))
            for db_name, _, _ in rows:
                with zf.open(f"{db_name}.dump", "w") as out:
                    proc = subprocess.Popen(
                        [
                            "docker", "exec", container,
                            "pg_dump", "-U", "postgres", "-Fc", db_name,
                        ],
                        stdout=subprocess.PIPE,
                    )
                    shutil.copyfileobj(proc.stdout, out)
                    if proc.wait() != 0:
                        raise subprocess.CalledProcessError(proc.returncode, proc.args)
        ensure_agent_owned(partial_path)
        os.replace(partial_path, backup)
    finally:
        Path(partial_path).unlink(missing_ok=True)

    for backup in recent_backups(
        "databases", recent_k=None,
    )[DATABASES_BACKUP_RETENTION:]:
        os.remove(os.path.join(DISKS_DIR, backup["name"]))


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


def _is_valid_disk_name(name: str) -> bool:
    if len(name) < 1 or len(name) > 32:
        return False
    return bool(VALID_NAME_REGEX.match(name))


def _check_jfs_mounted() -> bool:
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


def _get_model_proxy_stats():
    try:
        with open('/var/log/clawshell/stats.json') as f:
            stats = json.load(f)
    except FileNotFoundError:
        return {}
    return {key: stats[key] for key in ('prompt_tokens_total', 'completion_tokens_total')}


def _get_crons_unread_total():
    req = urllib.request.Request(
        f"{EVENT_API_BASE_URL}/api/v1/crons/unread-total",
        headers={"Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=EVENT_API_TIMEOUT_SECONDS) as response:
        data = json.loads(response.read().decode())
    return {"status": "ok", "total_unread": int(data.get("total_unread", 0) or 0)}


def _provision_profile(profile_id: str):
    """Prepare a profile outside profiles/ until all of its files are ready."""
    staging_home = f"/home/agent/profile-staging/{profile_id}"
    staging_path = f"{staging_home}/profiles/{profile_id}"

    docker_service_exec(
        "sandbox_env", "env", f"HERMES_HOME={staging_home}",
        "hermes", "profile", "create", profile_id, "--no-alias", "--no-skills",
        user="agent",
    )

    docker_service_exec(
        "sandbox_env", "copy-hermes-init.sh", "--seed", staging_path,
        user="agent",
    )
    write_profile_api_server_key(profile_id)
    docker_service_exec(
        "sandbox_env", "touch", f"{staging_path}/profile.yaml",
        user="agent",
    )


def _publish_staged_profiles(profile_ids: list[str]):
    if not profile_ids:
        return
    for profile_id in profile_ids:
        clear_profile_remnants(profile_id)
        os.rename(
            os.path.join(
                HERMES_PROFILE_STAGING_DIR, profile_id, "profiles", profile_id,
            ),
            os.path.join(HERMES_PROFILES_DIR, profile_id),
        )
    docker_service_exec(
        "sandbox_env", "python3", "-c",
        "from hermes_cli.gateway_multiplex_served import "
        "notify_multiplexer_profiles_changed; "
        "notify_multiplexer_profiles_changed('default')",
        user="agent",
    )


def _run_concurrently(tasks):
    if not tasks:
        return

    with ThreadPoolExecutor(max_workers=len(tasks)) as executor:
        futures = [
            executor.submit(task[0], *task[1:])
            for task in tasks
        ]
        for future in futures:
            future.result()


def _get_browser_egress_connect():
    container_id = docker_containers("wireguard-server")[0]
    dump = subprocess.run(
        ["docker", "exec", container_id, "wg", "show", "wg0", "dump"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()

    # Example `wg show wg0 dump` output (tab-separated, without a header):
    # LOCAL_PRIVATE_KEY  LOCAL_PUBLIC_KEY   51820  off
    # REMOTE_PUBLIC_KEY (none)  198.51.100.8:51820  10.8.255.254/32  1720000000  1024  2048  25
    wg_local_public_key = dump[0].split("\t")[1]
    peer = None
    for row in dump[1:]:
        peer_fields = row.split("\t")
        if peer_fields[3] == f"{BROWSER_EGRESS_WG_IP}/32":
            peer = peer_fields
            break

    healthy = bool(peer) and subprocess.run(
        ["docker", "exec", container_id, "nc", "-z", "-w", "2", BROWSER_EGRESS_WG_IP, "1080"],
        capture_output=True,
    ).returncode == 0

    return container_id, {
        "wg_local_public_key": wg_local_public_key,
        "browser_egress_wg_ip": BROWSER_EGRESS_WG_IP,
        "allowed_ips": "10.8.0.0/16",
        "wg_remote_public_key": peer[0] if peer else None,
        "latest_handshake": int(peer[4]) if peer else 0,
        "healthy": healthy,
    }


###################################
# Below are monitoring functions
###################################
def _monitor_indexing():
    global search_status

    while not shutdown_event.is_set():
        try:
            req = urllib.request.Request(
                f"{SEARCH_ENGINE_URL}/api/v1/status"
            )
            with urllib.request.urlopen(req, timeout=5) as response:
                search_status = json.loads(response.read())

            for _ in range(5):
                if shutdown_event.is_set():
                    break
                time.sleep(1)
        except Exception:
            for _ in range(5):
                if shutdown_event.is_set():
                    break
                time.sleep(1)


def _schedule_hermes_profiles_backup():
    # wait() returns True only on shutdown, so the first backup runs one
    # interval after startup, not on every manager restart.
    while not shutdown_event.wait(
        HERMES_PROFILES_AUTO_BACKUP_INTERVAL_SECONDS + random.uniform(60, 300),
    ):
        if (
            not provision_callback_completed()
            or os.path.exists(NO_AUTO_BACKUP_MARKERS["agents"])
        ):
            continue
        try:
            backup_agent_profiles()
        except Exception:
            traceback.print_exc()


def _schedule_databases_backup():
    while not shutdown_event.wait(
        DATABASES_AUTO_BACKUP_INTERVAL_SECONDS + random.uniform(60, 300),
    ):
        if os.path.exists(NO_AUTO_BACKUP_MARKERS["databases"]):
            continue
        try:
            backup_databases()
        except Exception:
            traceback.print_exc()


def _monitor_disk_usage():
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


def _monitor_disk_activity():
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
                        if _is_valid_disk_name(disk_name):
                            with disk_access_lock:
                                disk_accesses[disk_name] = timestamp
        except Exception:
            pass
        finally:
            if longrun_process and longrun_process.poll() is None:
                longrun_process.terminate()
        time.sleep(2)


@asynccontextmanager
async def lifespan(app: FastAPI):
    _init_db()
    recover_stopped_docker_services_on_reboot(shutdown_event)

    # A kill mid-backup skips the `finally` in _backup_browser_profile, leaving a
    # hidden partial zip that wastes disk space, so we clean up here.
    for partial in glob.glob(os.path.join(DISKS_DIR, PARTIAL_BACKUP_PREFIX + "*")):
        Path(partial).unlink(missing_ok=True)

    # Guacamole starts closed; the user turns it on from the console.
    restart_docker_service("guacamole", stop_only=True)

    thread_activity = threading.Thread(target=_monitor_disk_activity, daemon=True)
    thread_activity.start()

    thread_disk_usage = threading.Thread(target=_monitor_disk_usage, daemon=True)
    thread_disk_usage.start()


    thread_indexing = threading.Thread(target=_monitor_indexing, daemon=True)
    thread_indexing.start()

    thread_hermes_profiles_backup = threading.Thread(
        target=_schedule_hermes_profiles_backup, daemon=True,
    )
    thread_hermes_profiles_backup.start()

    thread_databases_backup = threading.Thread(
        target=_schedule_databases_backup, daemon=True,
    )
    thread_databases_backup.start()

    yield
    shutdown_event.set()
    if longrun_process and longrun_process.poll() is None:
        longrun_process.terminate()
    thread_activity.join(timeout=5)
    thread_disk_usage.join(timeout=5)
    thread_indexing.join(timeout=5)
    thread_hermes_profiles_backup.join(timeout=5)


###########################
# Below are API handlers
###########################
app = FastAPI(
    title="Sandbox Manager API",
    description=(
        "Manage this sandbox's worktrees, browser, egress, databases and agents. "
        "The user can also perform these operations from the sandbox console. "
        "Request bodies are JSON."
    ),
    openapi_url="/openapi.json",
    lifespan=lifespan,
)
app.include_router(reverse_tunnel.router)


@app.get("/api/v1/ready")
def is_ready():
    """Check storage readiness. Returns status:string.

    503: storage is not mounted.
    """
    if not _check_jfs_mounted():
        raise HTTPException(status_code=503, detail="JFS mount point not found!")
    else:
        return {"status": "ready"}


@app.post("/api/v1/restart")
def restart_sandbox():
    """Restart the agent container, ending the current agent session.

    Returns status:string.
    409: provisioning is still in progress.
    """
    # The entrypoint wipes profiles/* when the provision marker is absent, so
    # a user-triggered restart is only safe once provisioning completed.
    if not provision_callback_completed():
        raise HTTPException(status_code=409, detail="Provisioning is still in progress")
    restart_docker_service("sandbox_env")
    return {"status": "ok"}


@app.get("/api/v1/overview")
def get_overview():
    """Read aggregate status of worktrees, browser, db, agents, connectors, etc.

    A section that fails becomes {status: "error", detail: string}.
    """
    overview = {}

    try:
        overview["env_image"] = get_env_image()
    except Exception as e:
        overview["env_image"] = {"status": "error", "detail": str(e)}

    try:
        with urllib.request.urlopen("http://sandbox_env:8089/", timeout=1) as response:
            overview["homepage"] = "live" if response.status == 200 else "offline"
    except (urllib.error.URLError, OSError):
        overview["homepage"] = "offline"

    try:
        overview["disks"] = list_disks()
    except HTTPException as e:
        overview["disks"] = {"status": "error", "detail": e.detail}
    except Exception as e:
        overview["disks"] = {"status": "error", "detail": str(e)}

    if is_docker_service_stopped("web_browser"):
        # The browser is intentionally stopped. Skip the CDP probe: with the
        # container down, the HTTP call hangs until its 3s timeout, which alone
        # pushes /overview past the console's 5s poll deadline.
        overview["browser"] = {"status": "stopped"}
    else:
        try:
            overview["browser"] = get_browser_tabs()
        except HTTPException as e:
            overview["browser"] = {"status": "error", "detail": e.detail}
        except Exception as e:
            overview["browser"] = {"status": "error", "detail": str(e)}

    if is_docker_service_stopped("guacamole"):
        overview["guacamole"] = {"status": "stopped"}
    else:
        overview["guacamole"] = {"status": "ok"}

    try:
        overview["reverse_ssh"] = reverse_tunnel.list_ssh_clients()
    except Exception as e:
        overview["reverse_ssh"] = {"status": "error", "detail": str(e)}

    try:
        overview["db"] = list_db_and_tables()
    except HTTPException as e:
        overview["db"] = {"status": "error", "detail": e.detail}
    except Exception as e:
        overview["db"] = {"status": "error", "detail": str(e)}

    try:
        overview["agents"] = {"items": get_hermes_agents()}
    except HTTPException as e:
        overview["agents"] = {"status": "error", "detail": e.detail}
    except Exception as e:
        overview["agents"] = {"status": "error", "detail": str(e)}

    overview["initialization"] = _get_provision_callback_status()

    overview["modelproxy"] = _get_model_proxy_stats()

    if search_status:
        overview["search"] = search_status
    else:
        overview["search"] = {}

    try:
        items = []
        for agent in overview["agents"].get("items", []):
            for connector in get_configured_connectors(agent["id"]):
                items.append({
                    **connector,
                    "profile_id": agent["id"],
                    "profile_display_name": agent["display_name"],
                })
        overview["connectors"] = {
            "providers": sorted(set(item["provider"] for item in items)),
            "items": items,
        }
    except HTTPException as e:
        overview["connectors"] = {"status": "error", "detail": e.detail}
    except Exception as e:
        overview["connectors"] = {"status": "error", "detail": str(e)}

    try:
        overview["crons"] = _get_crons_unread_total()
    except HTTPException as e:
        overview["crons"] = {"status": "error", "detail": e.detail}
    except Exception as e:
        overview["crons"] = {"status": "error", "detail": str(e)}

    return overview


@app.get("/api/v1/disks")
def list_disks():
    """List worktrees: status:string, capacity_bytes:integer, disks:array.

    Each worktree has name:string, created_at:string, last_accessed_at:string,
    usage_bytes:integer.
    503: storage is not mounted.
    """
    if not _check_jfs_mounted():
        raise HTTPException(status_code=503, detail="JFS mount point not found!")

    with disk_access_lock:
        accesses = dict(disk_accesses)

    with usage_lock:
        usages = dict(usage_bytes)

    disks = []
    for item in os.listdir(DISKS_DIR):
        full_path = os.path.join(DISKS_DIR, item)
        if os.path.isdir(full_path) and _is_valid_disk_name(item):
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

    try:
        capacity_bytes = shutil.disk_usage(DISKS_DIR).total
    except Exception:
        capacity_bytes = 0

    return {
        "status": "ready",
        "capacity_bytes": capacity_bytes,
        "disks": disks
    }


@app.post("/api/v1/disk/{name}")
def create_disk(name: str):
    """Create a worktree. Returns status:string, name:string.

    400: invalid name (1-32 letters, digits, _, space or -).
    409: worktree already exists.
    """
    if not _is_valid_disk_name(name):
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


@app.post("/api/v1/clone/{old}/{new}")
def clone_disk(old: str, new: str):
    """Clone worktree old to new. Returns status:string, old:string, new:string.

    400: invalid name. 404: old does not exist. 409: new already exists.
    500: clone failed.
    """
    if not _is_valid_disk_name(old) or not _is_valid_disk_name(new):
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


@app.post("/api/v1/rename/{old}/{new}")
def rename_disk(old: str, new: str):
    """Rename worktree old to new. Returns status:string, old:string, new:string.

    400: invalid name. 404: old does not exist. 409: new already exists.
    """
    if not _is_valid_disk_name(old) or not _is_valid_disk_name(new):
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


@app.delete("/api/v1/disk/{name}")
def delete_disk(name: str):
    """Delete a worktree. Returns status:string, deleted:string.

    Contents are removed in the background.
    400: invalid name. 404: worktree does not exist.
    """
    if not _is_valid_disk_name(name):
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


@app.get("/api/v1/rsync/token")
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


@app.post("/api/v1/rsync/token")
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


@app.get("/api/v1/browser/tabs")
def get_browser_tabs():
    """Read browser tabs. Returns status:string, tab_count:integer, top_tabs:array.

    Each tab has id:string, title:string, url:string, faviconUrl:string.
    faviconUrl is 'cache:<url>' for an icon downloaded inside the sandbox
    (load it from /web-browser/api/favicon?url=<url>).
    500: browser is unreachable.
    """
    try:
        # Answer before the console gives up at 5s.
        with urllib.request.urlopen(
            f"{BROWSER_UI_API_BASE_URL}/api/tabs", timeout=3
        ) as response:
            data = json.loads(response.read().decode())

        tabs = [
            t for t in data if t.get("type") == "page" and t.get("url") != "about:blank"
        ]

        # Skip tabs without an icon, or the console shows a broken image for them.
        top_tabs = []
        for t in tabs:
            favicon_url = t.get("faviconUrl")
            if favicon_url and len(top_tabs) < MAX_FAVICONS:
                tab_info = {
                    "id": t.get("id"),
                    "title": t.get("title", ""),
                    "url": t.get("url", ""),
                    "faviconUrl": favicon_url
                }
                top_tabs.append(tab_info)

        return {"status": "ok", "tab_count": len(tabs), "top_tabs": top_tabs}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/v1/browser/tabs")
def close_browser_tabs():
    """Close all tabs in the shared browser. Returns status:string.

    500: browser is unreachable.
    """
    try:
        req = urllib.request.Request(
            f"{BROWSER_CDP_URL}/json/list", headers={"Host": "localhost"}
        )
        with urllib.request.urlopen(req) as response:
            data = json.loads(response.read().decode())

        pages = data

        # Open a new blank page
        req_new = urllib.request.Request(
            f"{BROWSER_CDP_URL}/json/new?about:blank",
            method="PUT",
            headers={"Host": "localhost"},
        )
        with urllib.request.urlopen(req_new) as res:
            res.read()

        # Close all old pages
        for p in pages:
            req_close = urllib.request.Request(
                f"{BROWSER_CDP_URL}/json/close/{p['id']}",
                method="PUT",
                headers={"Host": "localhost"},
            )
            try:
                with urllib.request.urlopen(req_close) as res:
                    res.read()
            except Exception:
                pass

        return {"status": "ok"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/v1/browser")
def start_browser():
    """Start or restart the browser. Returns done:boolean.

    500: restart failed.
    """
    restart_docker_service("web_browser")
    restart_docker_service("devtool_proxy")
    return {"done": True}


@app.delete("/api/v1/browser")
def stop_browser():
    """Stop the browser. Returns done:boolean.

    500: stop failed.
    """
    restart_docker_service("devtool_proxy", stop_only=True)
    restart_docker_service("web_browser", stop_only=True)
    return {"done": True}


@app.put("/api/v1/guacamole")
def start_guacamole():
    """Start or restart the remote desktop service. Returns done:boolean.

    500: restart failed.
    """
    restart_docker_service("guacamole")
    return {"done": True}


@app.delete("/api/v1/guacamole")
def stop_guacamole():
    """Stop the remote desktop service. Returns done:boolean.

    500: stop failed.
    """
    restart_docker_service("guacamole", stop_only=True)
    return {"done": True}


@app.post("/api/v1/db/{name}")
def create_user_db(name: str):
    """Create database db_{name} with its own user.

    Returns status, username, db_name, password, db_host (strings), db_port:integer.
    400: invalid name. 403: database limit reached. 409: database already exists.
    """
    if not DB_PASSWORD:
        raise HTTPException(status_code=500, detail="Database credentials not configured in manager")

    if not _is_valid_disk_name(name):
        raise HTTPException(status_code=400, detail="Invalid database name.")

    db_name = f"db_{name}"
    try:
        with _get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute('SELECT 1 FROM "CustomDatabase" WHERE db_name = %s', (db_name,))
                if cur.fetchone():
                    raise HTTPException(status_code=409, detail="Database name already exists")

                cur.execute('SELECT COUNT(*) FROM "CustomDatabase"')
                if cur.fetchone()[0] >= MAX_USER_DATABASES:
                    raise HTTPException(
                        status_code=403,
                        detail=f"Maximum of {MAX_USER_DATABASES} databases allowed"
                    )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    suffix = secrets.token_hex(4)
    username = f"user_{suffix}"
    password = secrets.token_urlsafe(16)

    try:
        _create_scoped_db(db_name, username, password)

        # Insert into credentials table
        with _get_db_connection(autocommit=True) as conn:
            conn.execute(
                'INSERT INTO "CustomDatabase" (username, db_name, password) VALUES (%s, %s, %s)',
                (username, db_name, password)
            )

        return {
            "status": "ok",
            "username": username,
            "db_name": db_name,
            "password": password,
            "db_host": DB_HOST,
            "db_port": DB_PORT
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/v1/db/{name}")
def delete_user_db(name: str):
    """Delete database db_{name} and its user. Returns status:string, db_name:string.

    404: database not found. 500: drop failed, e.g. it is still in use.
    """
    if not DB_PASSWORD:
        raise HTTPException(status_code=500, detail="Database credentials not configured in manager")

    db_name = f"db_{name}"
    try:
        with _get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute('SELECT username FROM "CustomDatabase" WHERE db_name = %s', (db_name,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Database credentials not found")
                username = row[0]

        # Drop DB and User (requires autocommit)
        with _get_db_connection(autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))
            conn.execute(sql.SQL("DROP USER IF EXISTS {}").format(sql.Identifier(username)))

        # Delete from credentials table
        with _get_db_connection(autocommit=True) as conn:
            conn.execute('DELETE FROM "CustomDatabase" WHERE db_name = %s', (db_name,))

        return {"status": "ok", "db_name": db_name}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/v1/db")
def list_db_and_tables():
    """List databases: status:string, total:integer, items:array.

    Each item has db_host, username, db_name, password (strings), db_port:integer,
    created_at:string|null, tables:array of strings.
    tables is empty when a database cannot be read.
    """
    if not DB_PASSWORD:
        raise HTTPException(status_code=500, detail="Database credentials not configured in manager")

    try:
        with _get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute('SELECT COUNT(*) FROM "CustomDatabase"')
                total = cur.fetchone()[0]

                cur.execute("""
                    SELECT username, db_name, password, created_at
                    FROM "CustomDatabase"
                    ORDER BY id DESC
                    """)
                rows = cur.fetchall()

        items = []
        for row in rows:
            db_name = row[1]
            tables = []
            try:
                with psycopg.connect(
                    host=DB_HOST, port=DB_PORT,
                    user=row[0], password=row[2], dbname=db_name
                ) as conn_db:
                    with conn_db.cursor() as cur:
                        cur.execute(
                            "SELECT tablename FROM pg_catalog.pg_tables "
                            "WHERE schemaname != 'pg_catalog' "
                            "AND schemaname != 'information_schema' "
                            "LIMIT 50"
                        )
                        tables = [r[0] for r in cur.fetchall()]
            except Exception as e:
                print(f"Failed to fetch tables for {db_name}: {e}")

            items.append({
                "db_host": DB_HOST,
                "db_port": DB_PORT,
                "username": row[0],
                "db_name": db_name,
                "password": row[2],
                "created_at": row[3].isoformat() if row[3] else None,
                "tables": tables
            })

        return {"status": "ok", "total": total, "items": items}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/v1/browser/egress-connect")
def get_browser_egress_connect():
    """Read the egress WireGuard connection.

    Returns status:string, wg_local_public_key:string, browser_egress_wg_ip:string,
    allowed_ips:string, wg_remote_public_key:string|null,
    latest_handshake:integer, healthy:boolean.
    """
    _, state = _get_browser_egress_connect()
    return {"status": "ok", **state}


@app.post("/api/v1/browser/egress-connect")
def update_browser_egress_connect(payload: dict = Body(
    ...,
    json_schema_extra={
        "properties": {"public_key": {"type": "string"}},
        "required": ["public_key"],
    },
)):
    """Set the egress device's WireGuard public key.

    Returns the same fields as GET; healthy may still be false.
    400: public_key is missing or invalid.
    """
    new_public_key = str(payload.get("public_key", "")).strip()
    if not new_public_key:
        raise HTTPException(status_code=400, detail="Missing public_key")

    container_id, state = _get_browser_egress_connect()
    command = ["docker", "exec", container_id, "wg", "set", "wg0"]
    if state["wg_remote_public_key"] and state["wg_remote_public_key"] != new_public_key:
        command += ["peer", state["wg_remote_public_key"], "remove"]
    command += ["peer", new_public_key, "allowed-ips", f"{BROWSER_EGRESS_WG_IP}/32"]

    try:
        subprocess.run(command, capture_output=True, text=True, check=True)
        subprocess.run(
            ["docker", "exec", container_id, "sh", "-c", "wg showconf wg0 > /config/wg_confs/wg0.conf"],
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise HTTPException(status_code=400, detail=e.stderr or "Invalid public_key") from e

    # The peer is installed immediately, but its handshake and SOCKS listener
    # can take a few seconds to become reachable on the first connection.
    deadline = time.monotonic() + 8
    while True:
        _, state = _get_browser_egress_connect()
        if state["healthy"] or time.monotonic() >= deadline:
            break
        time.sleep(0.5)

    return {"status": "ok", **state}


@app.get("/api/v1/browser/egress-switch")
def get_browser_egress_switch():
    """Read the egress switch.

    Returns status:string, enabled:boolean, wg_ip:string|null.
    """
    return {"status": "ok", **get_browser_egress()}


@app.put("/api/v1/browser/egress-switch")
def update_browser_egress_switch():
    """Switch egress on; restarts the browser.

    Returns status:string, enabled:boolean, wg_ip:string|null.
    500: restart failed.
    """
    state = set_browser_egress(BROWSER_EGRESS_WG_IP)
    _run_concurrently([
        (restart_docker_service, "proxy"),
        (restart_supervisor_program, "web_browser", "chromium"),
    ])
    return {"status": "ok", **state}


@app.delete("/api/v1/browser/egress-switch")
def delete_browser_egress_switch():
    """Switch egress off; restarts the browser.

    Returns status:string, enabled:boolean, wg_ip:null.
    500: restart failed.
    """
    state = set_browser_egress(None)
    _run_concurrently([
        (restart_docker_service, "proxy"),
        (restart_supervisor_program, "web_browser", "chromium"),
    ])
    return {"status": "ok", **state}


def _reload_connectors(category: str, profiles: list[dict]):
    print(f"Received reload for {category} connectors: {len(profiles)} profiles")
    try:
        for item in profiles:
            profile = item["profile_id"]
            if category == "IMs":
                update_connector_IMs(profile, item["rows"])
            elif category == "passwords":
                update_password_managers(profile, item["rows"])
            else:
                raise NotImplementedError(f"Unsupported connector category: {category}")
    except Exception as e:
        print(f"Failed to update {category} connectors: {e}")
        raise HTTPException(
            status_code=500, detail=f"{category} connector update failed: {e}",
        )

    # A routed profile reads its .env once when the gateway builds it.
    # Adapters live in the gateway process and read tokens only when (re)built.
    # Restart the program, not the container: the entrypoint deletes profiles/*
    # when the provision marker is absent.
    restart_supervisor_program(
        "sandbox_env", HERMES_GATEWAY_PROGRAM,
        config=SANDBOX_CORE_SUPERVISOR_CONF,
    )
    return {"status": "ok"}


@app.get("/api/v1/connectors")
def get_connectors(profile: str = Query(default="default")):
    """List a profile's connectors.

    Returns items:array of {provider:string, redacted_key:string}.
    """
    return {"items": get_configured_connectors(profile)}


@app.put("/api/v1/reload/connectors")
def reload_connectors(
    profiles: list[dict] = Body(..., json_schema_extra={
        "items": {"type": "object", "required": ["profile_id", "rows"],
            "properties": {
                "profile_id": {"type": "string"},
                "rows": {"type": "array", "items": {
                    "type": "object", "required": ["provider", "key"],
                    "properties": {
                        "provider": {"type": "string", "enum": [
                            "Discord", "Telegram", "Slack", "Feishu",
                            "Line", "Photon", "Weixin", "NaoNao", "Buzz",
                        ]},
                        "auth_method": {"type": "string", "default": "token"},
                        "key": {"type": "object", "additionalProperties": True,
                            "examples": [{"bot_token": "..."}]},
                    },
                }},
            }},
    }),
):
    """Replace connectors of the given profiles; restarts the agent gateway.

    Returns status:string.
    500: config update or restart failed.
    """
    with _agent_update_lock:
        return _reload_connectors("IMs", profiles)


@app.get("/api/v1/passwords")
def get_passwords(profile: str = Query(default="default")):
    """List the password managers configured for an agent.

    Returns items:array of {provider:string, redacted_key:string}.
    """
    return {"items": get_configured_passwords(profile)}


@app.put("/api/v1/reload/passwords")
def reload_passwords(
    profiles: list[dict] = Body(..., json_schema_extra={
        "items": {"type": "object", "required": ["profile_id", "rows"],
            "properties": {
                "profile_id": {"type": "string"},
                "rows": {"type": "array", "items": {
                    "type": "object", "required": ["provider", "key"],
                    "properties": {
                        "provider": {"type": "string", "enum": ["OnePassword", "Bitwarden"]},
                        "key": {"type": "object", "additionalProperties": True,
                            "examples": [{"service_account_token": "ops_..."}]},
                    },
                }},
            }},
    }),
):
    """Replace the password managers of the given agents; restarts the agent gateway.

    1Password: writes OP_SERVICE_ACCOUNT_TOKEN. Bitwarden: logs `bw` in with the
    API key inside the sandbox, unlocks it, and writes the BW_SESSION it returns.

    Returns status:string.
    500: login, config update, or restart failed.
    """
    with _agent_update_lock:
        return _reload_connectors("passwords", profiles)


@app.get("/api/v1/timezone")
def get_timezone():
    """Read the timezone. Returns timezone:string.

    404: agent config not found.
    """
    try:
        return get_hermes_timezone()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Hermes config file not found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read timezone: {e}")


@app.post("/api/v1/reload/timezone")
def reload_timezone(payload: dict = Body(..., json_schema_extra={
    "properties": {"timezone": {"type": "string", "examples": ["Asia/Tokyo"]}},
})):
    """Set the timezone; restarts the agent gateway and browser.

    Returns status:string.
    500: update or restart failed.
    """
    with _agent_update_lock:
        return _reload_timezone(payload)


def _reload_timezone(payload: dict):
    try:
        update_hermes_timezone(payload.get("timezone") or "")
    except Exception as e:
        print(f"Failed to update timezone: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    # Hermes and the browser consume the timezone files independently, so
    # restart both concurrently. Restart only the supervised programs: a
    # sandbox_env container restart re-runs the entrypoint, which deletes
    # profiles/* when the provision marker is absent, and a web_browser
    # container restart would drop the network namespace devtool_proxy uses.
    _run_concurrently([
        (
            restart_supervisor_program,
            "sandbox_env", HERMES_GATEWAY_PROGRAM, SANDBOX_CORE_SUPERVISOR_CONF,
        ),
        (restart_supervisor_program, "web_browser", "chromium"),
    ])
    return {"status": "ok"}


@app.get("/api/v1/prompt/persona")
def get_persona_prompt(profile: str = Query(default="default")):
    """Read a profile's persona prompt.

    Returns prompt:string, word_count:integer, word_limit:integer.
    404: persona file not found.
    """
    try:
        return get_hermes_persona_prompt(profile)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Persona prompt file not found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read persona prompt: {e}")


@app.put("/api/v1/prompt/persona")
def update_persona_prompt(profiles: list[dict] = Body(..., json_schema_extra={
    "items": {"type": "object", "required": ["profile_id", "prompt"],
        "properties": {"profile_id": {"type": "string"},
            "prompt": {"type": "string"}}},
})):
    """Update persona prompts of the given profiles.

    Returns status:string, items:array of {profile_id:string, word_count:integer,
    word_limit:integer}.
    400: a prompt is empty or over the word limit.
    """
    with _agent_update_lock:
        return _update_persona_prompt(profiles)


def _update_persona_prompt(profiles: list[dict]):
    try:
        results = [
            {
                "profile_id": item["profile_id"],
                **update_hermes_persona_prompt(
                    item["prompt"],
                    item["profile_id"],
                ),
            }
            for item in profiles
        ]
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update persona prompt: {e}")

    return {"status": "ok", "items": results}


@app.get("/api/v1/agents")
def list_agents():
    """List agent profiles: agents:array.

    Each has id:string, display_name:string|null, model_rid:integer|null,
    model:object|null.
    """
    return {"agents": get_hermes_agents()}


# Serializes agent updates so fixed staging directories have one writer.
_agent_update_lock = threading.RLock()


@app.put("/api/v1/reload/agents")
def update_agents(agents: list[dict] = Body(embed=True, json_schema_extra={
    "items": {"type": "object", "required": ["id", "model"], "properties": {
        "id": {"type": "string", "description": "First must be default."},
        "display_name": {"type": ["string", "null"]},
        "model_rid": {"type": ["integer", "null"]},
        "model": {"type": ["object", "null"],
            "required": ["provider", "model_id", "key"], "properties": {
                "provider": {"type": "string"},
                "model_id": {"type": "string"},
                "auth_method": {"type": "string", "default": "token"},
                "custom_base_url": {"type": "string",
                    "examples": ["https://api.example.com"]},
                "key": {"type": "object", "additionalProperties": True,
                    "examples": [{"key": "..."}]},
            }},
    }},
})):
    """Replace the full agent list; omitted profiles are deleted.

    Restarts the model proxy. Returns status:string.
    400: first agent is not default, too many agents, invalid or duplicate ID.
    500: update failed.
    """
    with _agent_update_lock:
        return _update_agents(agents)


def _update_agents(agents: list[dict]):
    if not agents or agents[0].get("id") != "default":
        raise HTTPException(status_code=400, detail="Default agent must be first")
    if len(agents) > MAX_SANDBOX_AGENTS:
        raise HTTPException(status_code=400, detail="Agent limit reached")

    # validate input agents
    new_profile_ids = set()
    for agent in agents:
        profile_id = agent["id"] or f"agent-{secrets.token_hex(8)}"
        if not PROFILE_NAME_REGEX.fullmatch(profile_id):
            raise HTTPException(status_code=400, detail="Invalid agent name")
        if profile_id in new_profile_ids:
            raise HTTPException(status_code=400, detail="Duplicate agent ID")
        agent["id"] = profile_id
        new_profile_ids.add(profile_id)

    staged_profiles = []
    try:
        old_profiles = {
            agent["id"]: agent["display_name"]
            for agent in get_hermes_agents()
        }
        for agent in agents:
            profile_id = agent["id"]
            display_name = agent.get("display_name")
            if profile_id not in old_profiles:
                staged_profiles.append(profile_id)
                _provision_profile(profile_id)
            set_hermes_agent(profile_id, display_name, agent.get("model_rid"))

        for profile in old_profiles.keys() - new_profile_ids:
            docker_service_exec(
                "sandbox_env", "hermes", "profile", "delete", profile, "--yes",
                user="agent",
            )

        reload_profile_configs([
            (agent["id"], agent["model"])
            for agent in agents
        ])

        restart_docker_service("sandbox_model_proxy")

        # Publish complete profiles only after their model credentials are loaded.
        _publish_staged_profiles(staged_profiles)
    except Exception as e:
        print(f"Failed to update agents: {e}")
        raise HTTPException(status_code=500, detail=f"Agent update failed: {e}")
    finally:
        cleanup_staged_profiles(staged_profiles)

    # Drop event rows of profiles that no longer exist. The full list is sent
    # every time, so a failed request is corrected by the next agent update.
    req = urllib.request.Request(
        f"{EVENT_API_BASE_URL}/api/v1/profiles",
        data=json.dumps([agent["id"] for agent in agents]).encode(),
        headers={"Content-Type": "application/json"},
        method="DELETE",
    )
    urllib.request.urlopen(req, timeout=EVENT_API_TIMEOUT_SECONDS).close()

    return {"status": "ok"}


@app.get("/api/v1/backups")
def recent_backups(
    kind: Literal["agents", "browser", "databases"],
    recent_k: int | None = Query(10, ge=0, le=10),
) -> list[dict]:
    """List backups of `kind` in the worktrees root, newest first.

    Returns array[{name:string, timestamp:string}], with at most 10 backups
    for HTTP requests. Timestamp is the file's modification time in UTC.
    Internal calls pass `recent_k=None` to include all backups for pruning.
    """
    # No _agent_update_lock: an agent backup holds it for minutes.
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


def _run_backup(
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


@app.put("/api/v1/agents/backup")
def backup_agent_profiles():
    """Back up all agent profiles to a zip in the worktrees root, and delete
    older agent backups so that only the newest 3 remain.

    Returns status:string. 202: the backup is still running after
    BACKUP_REPLY_WAIT_SECONDS; it continues, so check /worktrees for the new
    zip later.
    409: a previous agent backup is still running.
    """
    return _run_backup("agents", _backup_agent_profiles)


@app.get("/api/v1/{kind}/auto-backup")
def get_auto_backup(kind: Literal["agents", "databases"]):
    """Read whether `kind` is backed up every 3 hours.

    Returns status:string, enabled:boolean.
    """
    return {
        "status": "ok",
        "enabled": not os.path.exists(NO_AUTO_BACKUP_MARKERS[kind]),
    }


@app.put("/api/v1/{kind}/auto-backup")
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


@app.put("/api/v1/databases/backup")
def backup_databases():
    """Back up all user databases to a zip in the worktrees root, and delete
    older database backups so that only the newest one remains. Without user
    databases, no zip is written.

    Returns status:string. 202: the backup is still running after
    BACKUP_REPLY_WAIT_SECONDS; it continues, so check /worktrees for the new
    zip later.
    409: a previous database backup is still running.
    """
    return _run_backup("databases", _backup_databases)


@app.put("/api/v1/databases/restore")
def restore_databases(name: str = Body(embed=True)):
    """Replace every database in the backup zip `name` in the worktrees root
    with its backup, keeping the database name, username, and password saved
    in the zip. Other databases stay as they are.

    Returns status:string. 404: the backup zip does not exist.
    """
    if not (backup := _existing_backup_file(name)):
        raise HTTPException(status_code=404, detail="Backup not found")
    container = docker_containers("db")[0]
    with zipfile.ZipFile(backup) as zf:
        for db in json.loads(zf.read("manifest.json")):
            with _get_db_connection(autocommit=True) as conn:
                conn.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        sql.Identifier(db["db_name"])
                    )
                )
                conn.execute(
                    'DELETE FROM "CustomDatabase" WHERE db_name = %s',
                    (db["db_name"],),
                )
                conn.execute(
                    'INSERT INTO "CustomDatabase" (username, db_name, password)'
                    ' VALUES (%s, %s, %s)',
                    (db["username"], db["db_name"], db["password"]),
                )
            _create_scoped_db(db["db_name"], db["username"], db["password"])
            with zf.open(f"{db['db_name']}.dump") as dump:
                proc = subprocess.Popen(
                    [
                        "docker", "exec", "-i", container,
                        "pg_restore", "-U", "postgres", "--no-owner",
                        "--role", db["username"], "-d", db["db_name"],
                    ],
                    stdin=subprocess.PIPE,
                )
                shutil.copyfileobj(dump, proc.stdin)
                proc.stdin.close()
                if proc.wait() != 0:
                    raise subprocess.CalledProcessError(proc.returncode, proc.args)
    return {"status": "ok"}


@app.put("/api/v1/agents/restore")
def restore_agent_profiles(name: str = Body(embed=True)):
    """Restore all agent profiles from the backup zip `name` in the worktrees
    root.

    The restore removes every agent's model and messaging apps, and the user
    sets them again in the UI. The agents are stopped while the restore runs,
    so the calling agent's turn ends. The agent should therefore tell the
    user before calling.
    Returns status:string. 404: the backup zip does not exist.
    """
    with _agent_update_lock:
        return _restore_agent_profiles(name)


def _restore_agent_profiles(name: str):
    if not _existing_backup_file(name):
        raise HTTPException(status_code=404, detail="Backup not found")
    # Stop the gateway to prevent concurrent writes while restoring state.db.
    # `hermes import` neither stops it nor, inside a container, restarts it;
    # _reload_connectors below restarts it.
    docker_service_exec(
        "sandbox_env", "supervisorctl", "-c", SANDBOX_CORE_SUPERVISOR_CONF,
        "stop", HERMES_GATEWAY_PROGRAM,
    )
    # Current: [default, Alice, Bob]. Backup: [default, Bob].
    # Import mixes files by folder name, e.g. two unrelated Bobs. Delete Alice
    # and Bob first. Hermes cannot delete default, so default's files still mix.
    for agent in get_hermes_agents()[1:]:
        docker_service_exec(
            "sandbox_env", "hermes", "profile", "delete", agent["id"], "--yes",
            user="agent",
        )
    clear_profile_tombstones()
    docker_service_exec(
        "sandbox_env", "hermes", "import", "--force",
        os.path.join("/worktrees", name), user="agent",
    )
    docker_service_exec(
        "sandbox_env", "copy-hermes-init.sh", "--only-bundled-files",
        user="agent",
    )
    agents = [
        {**agent, "model_rid": None, "model": None}
        for agent in get_hermes_agents()
    ]
    _update_agents(agents)
    return _reload_connectors(
        "IMs", [{"profile_id": agent["id"], "rows": []} for agent in agents]
    )


def _backup_browser_profile(retention: int):
    backup = _new_backup_path(DISKS_DIR, "browser-profile")
    # Zipping can take minutes. If a partial zip is listed, deleting the
    # sandbox counts it as the latest backup, and the new sandbox restores a
    # broken zip. So write to a temporary name first.
    partial_path = os.path.join(
        DISKS_DIR, PARTIAL_BACKUP_PREFIX + os.path.basename(backup),
    )
    with _agent_update_lock:
        running = bool(docker_containers("web_browser"))
        if running:
            # Stop the container, not just Chromium, so autoheal cannot restart it.
            stop_browser()
        try:
            shutil.make_archive(
                partial_path.removesuffix(".zip"), "zip", BROWSER_PROFILE_DIR,
            )
            ensure_agent_owned(partial_path)
            os.replace(partial_path, backup)
        finally:
            Path(partial_path).unlink(missing_ok=True)
            if running:
                start_browser()
        for backup in recent_backups("browser", recent_k=None)[retention:]:
            os.remove(os.path.join(DISKS_DIR, backup["name"]))


@app.put("/api/v1/browser/backup")
def backup_browser_profile(retention: int = Body(3, embed=True, ge=1)):
    """Back up the browser profile to a zip in the worktrees root, and delete
    older browser backups so that only the newest `retention` remain.

    A running browser is stopped while the backup runs and started again
    afterwards; a stopped browser stays stopped.
    Returns status:string. 202: the backup is still running after
    BACKUP_REPLY_WAIT_SECONDS; it continues, so check /worktrees for the new
    zip later.
    409: a previous browser backup is still running.
    """
    return _run_backup("browser", _backup_browser_profile, retention)


@app.put("/api/v1/browser/restore")
def restore_browser_profile(name: str = Body(embed=True)):
    """Replace the browser profile with the backup zip `name` in the worktrees
    root.

    A running browser is stopped while the restore runs and started again
    afterwards; a stopped browser stays stopped.
    Returns status:string. 404: the backup zip does not exist.
    """
    with _agent_update_lock:
        if not (backup := _existing_backup_file(name)):
            raise HTTPException(status_code=404, detail="Backup not found")
        running = bool(docker_containers("web_browser"))
        if running:
            stop_browser()
        try:
            # The profile folder is a volume mount, so empty it instead of removing it.
            subprocess.run(
                ["find", BROWSER_PROFILE_DIR, "-mindepth", "1", "-delete"], check=True,
            )
            shutil.unpack_archive(backup, BROWSER_PROFILE_DIR, "zip")
            owner = os.stat(BROWSER_PROFILE_DIR)
            subprocess.run(
                ["chown", "-R", f"{owner.st_uid}:{owner.st_gid}", BROWSER_PROFILE_DIR],
                check=True,
            )
        finally:
            if running:
                start_browser()
    return {"status": "ok"}


##############################################
# Below are initialization process functions
##############################################
def _slow_ready_test():
    gateway_url = "http://gateway/mgr/api/v1/ready"
    for _ in range(30):
        try:
            with urllib.request.urlopen(gateway_url, timeout=2) as response:
                if response.status == 200:
                    return True
        except Exception as e:
            print(f"Gateway API readiness check failed: {e}")
        time.sleep(3)
    return False


def _track_provision_job(api_prefix, job_id, jwt_cookie_name, jwt, timeout_seconds=30):
    job_url = f"{api_prefix.rstrip('/')}/api/v1/job/{job_id}"
    deadline = time.time() + timeout_seconds

    while time.time() < deadline:
        req = urllib.request.Request(job_url, method="GET")
        if jwt_cookie_name and jwt:
            req.add_header("Cookie", f"{jwt_cookie_name}={jwt}")
        try:
            with _open_control_plane_request(req) as response:
                body = response.read().decode("utf-8")
                payload = json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            print(f"Provision job poll HTTP error for {job_id}: {e.code}")
        except urllib.error.URLError as e:
            print(f"Provision job poll URL error for {job_id}: {e.reason}")
        except Exception as e:
            print(f"Provision job poll failed for {job_id}: {e}")
        else:
            status = payload.get("status")
            if status == "finished":
                print(f"Provision job {job_id} finished")
                return True
            if status == "failed":
                print(f"Provision job {job_id} failed: {payload.get('error_message') or payload.get('error')}")
                return False

        time.sleep(3)

    print(f"Provision job {job_id} did not finish within {timeout_seconds} seconds")
    return False


def _ready_loopback(agents):
    global provision_callback_error

    def set_loopback_error(msg):
        global provision_callback_error
        print(f"Initial agent loopback failed: {msg}")
        provision_callback_error = msg

    if not _slow_ready_test():
        set_loopback_error("local API did not become ready for too long")
        return

    restore = os.environ["SANDBOX_RESTORE"].split(",")
    restore_func = {
        "browser": restore_browser_profile,
        "databases": restore_databases,
    }
    for kind in restore_func.keys() & restore:
        try:
            if backups := recent_backups(kind, recent_k=1):
                restore_func[kind](backups[0]["name"])
        except Exception as e:
            print(f"Initial {kind} backup restore failed; continuing startup: {e}")

    if "agents" in restore:
        try:
            if backups := recent_backups("agents", recent_k=1):
                # Leave the marker to the callback below: if the callback fails,
                # the next start restores from the same backup and retries it.
                with _agent_update_lock:
                    _restore_agent_profiles(backups[0]["name"])
                # Pass restored profiles to the callback below to synchronize
                # model bindings and profile references with the central database.
                agents = [
                    {
                        "id": agent["id"],
                        "display_name": agent["display_name"],
                        "model_rid": None,
                    }
                    for agent in get_hermes_agents()
                ]
        except Exception as e:
            # Do not send the callback below: its initial agents list holds
            # only the default agent, so the reload would delete every
            # restored profile.
            set_loopback_error(f"agents backup restore failed: {e}")
            return
        finally:
            # This function runs only while the marker is absent, so a marker
            # now came from the zip: drop it, so a failed restore or callback
            # makes the next start restore again, and scheduled backups skip
            # this sandbox instead of replacing the good zips with its state.
            Path(PROVISION_CALLBACK_MARKER).unlink(missing_ok=True)

    jwt = os.environ.get("SANDBOX_JWT")
    jwt_cookie_name = os.environ.get("JWT_COOKIE_NAME")
    provision_id = os.environ.get("SANDBOX_PROVISION_ID")
    api_prefix = os.environ.get("SANDBOX_PROVISION_API_CALLBK_PREFIX")

    if not jwt or not api_prefix or not provision_id:
        missing = []
        if not jwt:
            missing.append("SANDBOX_JWT")
        if not api_prefix:
            missing.append("SANDBOX_PROVISION_API_CALLBK_PREFIX")
        if not provision_id:
            missing.append("SANDBOX_PROVISION_ID")
        set_loopback_error(f"provision callback skipped; missing env vars: {', '.join(missing)}")
        return

    url = f"{api_prefix}/api/v1/sandbox/agents/{provision_id}"
    data = json.dumps({"agents": agents}).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="PUT")
    req.add_header("Cookie", f"{jwt_cookie_name}={jwt}")
    req.add_header("Content-Type", "application/json")
    for i in range(30):
        try:
            print('[callback]', req)
            with _open_control_plane_request(req) as response:
                body = response.read().decode("utf-8")
                callback_payload = json.loads(body) if body else {}
                print(f"Callback successful: {response.status}, payload: {callback_payload}")

                # The agent callback returns the reload job for initial agents.
                reload_job_id = callback_payload["reload_job_id"]
                if not _track_provision_job(api_prefix, reload_job_id, jwt_cookie_name, jwt):
                    set_loopback_error(f"reload job failed or timed out: {reload_job_id}")
                    return
                # The sandbox_env entrypoint deletes profiles/* on startup when this marker
                # is absent (a failed initial callback leaves it absent). Record that the
                # requested profiles are provisioned so a later sandbox_env restart keeps
                # them.
                # Mark completion only after connector cleanup and gateway restart succeed.
                # The central job must also finish its database updates first.
                provision_callback_completed(True)
                return

        except urllib.error.HTTPError as e:
            print(f"Callback HTTP error: {e.code}")
        except urllib.error.URLError as e:
            print(f"Callback URL error: {e.reason}")
        except Exception as e:
            print(f"Callback failed: {e}")
        time.sleep(10)

    print("Provision callback failed after too many retries.")
    set_loopback_error("provision callback failed after too many retries")


def _get_initial_agents() -> list:
    agents_raw = os.environ.get("SANDBOX_INIT_AGENTS")
    print(f"SANDBOX_INIT_AGENTS before parsing: {agents_raw!r}")
    try:
        agents = json.loads(agents_raw) if agents_raw else []
    except (json.JSONDecodeError, TypeError):
        agents = []
    print(f"SANDBOX_INIT_AGENTS after parsing: {agents}")
    return agents if isinstance(agents, list) else []


def _init_disks():
    os.makedirs(DISKS_DIR, exist_ok=True)
    os.makedirs(BIRTH_DIR, exist_ok=True)
    ensure_agent_owned(DISKS_DIR)

    if not os.path.exists(os.path.join(DISKS_DIR, INIT_DISK_NAME)):
        create_disk(INIT_DISK_NAME)


def _init_tutorial_disk(locale):
    if not locale:
        return

    tmp_path = os.path.join(DISKS_DIR, "tutorial_tmp")
    try:
        subprocess.run(
            ["git", "clone", "-b", "deploy", "--depth", "1", TUTORIAL_GIT_REPO, tmp_path],
            check=True
        )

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


if __name__ == "__main__":
    assert _check_jfs_mounted()
    _init_disks()
    reverse_tunnel.init()

    init_locale = os.environ.get("SANDBOX_INIT_LOCALE")
    _init_tutorial_disk(init_locale)

    init_tz = os.environ.get("SANDBOX_INIT_TIME_ZONE")
    if init_tz:
        try:
            update_hermes_timezone(init_tz)
        except Exception as e:
            print(f"Failed to set initial timezone: {e}")

    # Trigger startup indexing before the API server accepts traffic
    try:
        req = urllib.request.Request(
            f"{SEARCH_ENGINE_URL}/api/v1/index", method="POST"
        )
        urllib.request.urlopen(req, timeout=5)
        print("Startup indexing triggered.")
    except Exception as e:
        print(f"Startup indexing trigger failed: {e}")

    if not provision_callback_completed():
        # Do not run this synchronously: _ready_loopback() waits for Uvicorn's
        # /ready endpoint before notifying the control plane, whose reload job
        # calls back into this manager's /api/v1/reload/agents endpoint.
        ready_loopback_thread = threading.Thread(
            target=_ready_loopback,
            args=(_get_initial_agents(),),
            daemon=True
        )
        ready_loopback_thread.start()

    uvicorn.run(app, host="0.0.0.0", port=8000)
