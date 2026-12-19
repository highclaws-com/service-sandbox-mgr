import json
import os
import shutil
import subprocess
import time
import urllib.request
import zipfile
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException

from agents import agent_update_lock
from backup import (
    PARTIAL_BACKUP_PREFIX,
    existing_backup_file,
    new_backup_path,
    prune_backups,
    run_backup,
)
from disks import DISKS_DIR
from docker_utils import (
    docker_containers,
    restart_docker_service,
    restart_supervisor_program,
    run_concurrently,
)
from file_config import (
    ensure_agent_owned,
    get_browser_egress,
    set_browser_egress,
)

# Browser
BROWSER_HOST = os.environ.get("BROWSER_HOST", "web_browser")
BROWSER_PORT = os.environ.get("BROWSER_PORT", "9223")
BROWSER_CDP_URL = f"http://{BROWSER_HOST}:{BROWSER_PORT}"
BROWSER_UI_API_BASE_URL = os.environ.get("BROWSER_UI_API_BASE_URL").rstrip("/")
MAX_FAVICONS = int(os.environ.get("MAX_FAVICONS", "8"))
BROWSER_EGRESS_WG_IP = os.environ.get("BROWSER_EGRESS_WG_IP", "")
BROWSER_PROFILE_DIR = os.environ["BROWSER_PROFILE_DIR"]

router = APIRouter()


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
        "has_preshared_key": bool(peer) and peer[1] != "(none)",
        "latest_handshake": int(peer[4]) if peer else 0,
        "healthy": healthy,
    }


@router.get("/api/v1/browser/tabs")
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

        top_tabs = [
            {
                "id": t.get("id"),
                "title": t.get("title", ""),
                "url": t.get("url", ""),
                "faviconUrl": t.get("faviconUrl") or "",
            }
            for t in tabs[:MAX_FAVICONS]
        ]

        return {"status": "ok", "tab_count": len(tabs), "top_tabs": top_tabs}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/api/v1/browser/tabs")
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


@router.put("/api/v1/browser")
def start_browser():
    """Start or restart the browser. Returns done:boolean.

    500: restart failed.
    """
    restart_docker_service("web_browser")
    restart_docker_service("devtool_proxy")
    return {"done": True}


@router.delete("/api/v1/browser")
def stop_browser():
    """Stop the browser. Returns done:boolean.

    500: stop failed.
    """
    restart_docker_service("devtool_proxy", stop_only=True)
    restart_docker_service("web_browser", stop_only=True)
    return {"done": True}


@router.get("/api/v1/browser/egress-connect")
def get_browser_egress_connect():
    """Read the egress WireGuard connection.

    Returns status:string, wg_local_public_key:string, browser_egress_wg_ip:string,
    allowed_ips:string, wg_remote_public_key:string|null,
    has_preshared_key:boolean, latest_handshake:integer, healthy:boolean.
    """
    _, state = _get_browser_egress_connect()
    return {"status": "ok", **state}


@router.post("/api/v1/browser/egress-connect")
def update_browser_egress_connect(payload: dict = Body(
    ...,
    json_schema_extra={
        "properties": {
            "public_key": {"type": "string"},
            "preshared_key": {"type": "string"},
        },
        "required": ["public_key"],
    },
)):
    """Set the egress device's WireGuard public key and preshared key.

    Omit preshared_key to keep a registered device's key or send "" to clear it.
    Returns the same fields as GET; healthy may still be false.
    400: public_key is missing, or a key is invalid.
    """
    new_public_key = str(payload.get("public_key", "")).strip()
    if not new_public_key:
        raise HTTPException(status_code=400, detail="Missing public_key")
    preshared_key = str(payload.get("preshared_key", "")).strip()

    container_id, state = _get_browser_egress_connect()
    command = ["docker", "exec", "-i", container_id, "wg", "set", "wg0"]
    if state["wg_remote_public_key"] and state["wg_remote_public_key"] != new_public_key:
        command += ["peer", state["wg_remote_public_key"], "remove"]
    command += ["peer", new_public_key, "allowed-ips", f"{BROWSER_EGRESS_WG_IP}/32"]
    if "preshared_key" in payload:
        command += ["preshared-key", "/dev/stdin" if preshared_key else "/dev/null"]

    try:
        subprocess.run(
            command, input=preshared_key, capture_output=True, text=True, check=True,
        )
        subprocess.run(
            ["docker", "exec", container_id, "sh", "-c", "wg showconf wg0 > /config/wg_confs/wg0.conf"],
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise HTTPException(status_code=400, detail=e.stderr or "Invalid key") from e

    # The peer is installed immediately, but its handshake and SOCKS listener
    # can take a few seconds to become reachable on the first connection.
    deadline = time.monotonic() + 8
    while True:
        _, state = _get_browser_egress_connect()
        if state["healthy"] or time.monotonic() >= deadline:
            break
        time.sleep(0.5)

    return {"status": "ok", **state}


@router.get("/api/v1/browser/egress-switch")
def get_browser_egress_switch():
    """Read the egress switch.

    Returns status:string, enabled:boolean, wg_ip:string|null.
    """
    return {"status": "ok", **get_browser_egress()}


@router.put("/api/v1/browser/egress-switch")
def update_browser_egress_switch():
    """Switch egress on; restarts the browser.

    Returns status:string, enabled:boolean, wg_ip:string|null.
    500: restart failed.
    """
    state = set_browser_egress(BROWSER_EGRESS_WG_IP)
    run_concurrently([
        (restart_docker_service, "proxy"),
        (restart_supervisor_program, "web_browser", "chromium"),
    ])
    return {"status": "ok", **state}


@router.delete("/api/v1/browser/egress-switch")
def delete_browser_egress_switch():
    """Switch egress off; restarts the browser.

    Returns status:string, enabled:boolean, wg_ip:null.
    500: restart failed.
    """
    state = set_browser_egress(None)
    run_concurrently([
        (restart_docker_service, "proxy"),
        (restart_supervisor_program, "web_browser", "chromium"),
    ])
    return {"status": "ok", **state}


def _write_browser_profile_zip(partial_path):
    def raise_walk_error(error):
        raise error

    profile = Path(BROWSER_PROFILE_DIR)
    with zipfile.ZipFile(partial_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for root, dirs, files in os.walk(profile, onerror=raise_walk_error):
            directory = Path(root)
            if directory == profile / "Default" / "Service Worker" and "CacheStorage" in dirs:
                dirs.remove("CacheStorage")
            for name in dirs:
                path = directory / name
                archive.write(path, path.relative_to(profile))
            for name in files:
                path = directory / name
                if path.is_file():
                    archive.write(path, path.relative_to(profile))


def _backup_browser_profile():
    backup = new_backup_path(DISKS_DIR, "browser-profile")
    # Zipping can take minutes. If a partial zip is listed, deleting the
    # sandbox counts it as the latest backup, and the new sandbox restores a
    # broken zip. So write to a temporary name first.
    partial_path = os.path.join(
        DISKS_DIR, PARTIAL_BACKUP_PREFIX + os.path.basename(backup),
    )
    with agent_update_lock:
        running = bool(docker_containers("web_browser"))
        if running:
            # Stop the container, not just Chromium, so autoheal cannot restart it.
            stop_browser()
        try:
            _write_browser_profile_zip(partial_path)
            ensure_agent_owned(partial_path)
            os.replace(partial_path, backup)
        finally:
            Path(partial_path).unlink(missing_ok=True)
            if running:
                start_browser()
        prune_backups("browser")


@router.put("/api/v1/browser/backup")
def backup_browser_profile():
    """Back up the browser profile to a zip in the worktrees root, and delete
    older browser backups so that only the newest `retention` remain; see
    /api/v1/browser/auto-backup.

    A running browser is stopped while the backup runs and started again
    afterwards; a stopped browser stays stopped.
    Returns status:string. 202: the backup is still running after
    BACKUP_REPLY_WAIT_SECONDS; it continues, so check /worktrees for the new
    zip later.
    409: a previous browser backup is still running.
    """
    return run_backup("browser", _backup_browser_profile)


@router.put("/api/v1/browser/restore")
def restore_browser_profile(name: str = Body(embed=True)):
    """Replace the browser profile with the backup zip `name` in the worktrees
    root.

    A running browser is stopped while the restore runs and started again
    afterwards; a stopped browser stays stopped.
    Returns status:string. 404: the backup zip does not exist.
    """
    with agent_update_lock:
        if not (backup := existing_backup_file(name)):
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
