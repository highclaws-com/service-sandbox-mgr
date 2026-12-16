import json
import os
import threading
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException

import agents
import backup
import browser
import databases
import disks
import provision
import reverse_tunnel
from docker_utils import (
    get_versions,
    is_docker_service_stopped,
    recover_stopped_docker_services_on_reboot,
    restart_docker_service,
)
from file_config import (
    get_configured_connectors,
    get_hermes_agents,
    provision_callback_completed,
    update_hermes_timezone,
)

# Search engine
SEARCH_ENGINE_URL = os.environ["SEARCH_ENGINE_URL"].rstrip("/")

shutdown_event = threading.Event()

search_status = None


########################################
# Below are internal utility functions
########################################
def _get_model_proxy_stats():
    try:
        with open('/var/log/clawshell/stats.json') as f:
            stats = json.load(f)
    except FileNotFoundError:
        return {}
    return {key: stats[key] for key in ('prompt_tokens_total', 'completion_tokens_total')}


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


@asynccontextmanager
async def lifespan(app: FastAPI):
    databases.init_db()
    recover_stopped_docker_services_on_reboot(shutdown_event)

    backup.remove_partial_backups()

    # Guacamole starts closed; the user turns it on from the console.
    restart_docker_service("guacamole", stop_only=True)

    thread_activity = threading.Thread(
        target=disks.monitor_disk_activity,
        args=(shutdown_event,),
        daemon=True,
    )
    thread_activity.start()

    thread_disk_usage = threading.Thread(
        target=disks.monitor_disk_usage,
        args=(shutdown_event,),
        daemon=True,
    )
    thread_disk_usage.start()


    thread_indexing = threading.Thread(target=_monitor_indexing, daemon=True)
    thread_indexing.start()

    thread_hermes_profiles_backup = threading.Thread(
        target=backup.schedule_auto_backup,
        args=("agents", agents.backup_agent_profiles, shutdown_event),
        daemon=True,
    )
    thread_hermes_profiles_backup.start()

    thread_databases_backup = threading.Thread(
        target=backup.schedule_auto_backup,
        args=("databases", databases.backup_databases, shutdown_event),
        daemon=True,
    )
    thread_databases_backup.start()

    yield
    shutdown_event.set()
    disks.stop_disk_activity()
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
app.include_router(agents.router)
app.include_router(backup.router)
app.include_router(browser.router)
app.include_router(databases.router)
app.include_router(disks.router)
app.include_router(reverse_tunnel.router)


@app.get("/api/v1/ready")
def is_ready():
    """Check storage readiness. Returns status:string.

    503: storage is not mounted.
    """
    if not disks.check_jfs_mounted():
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
        overview["versions"] = get_versions()
    except Exception as e:
        overview["versions"] = {"status": "error", "detail": str(e)}

    try:
        with urllib.request.urlopen("http://sandbox_env:8089/", timeout=1) as response:
            overview["homepage"] = "live" if response.status == 200 else "offline"
    except (urllib.error.URLError, OSError):
        overview["homepage"] = "offline"

    try:
        overview["disks"] = disks.list_disks()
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
            overview["browser"] = browser.get_browser_tabs()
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
        overview["db"] = databases.list_db_and_tables()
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

    overview["initialization"] = provision.get_provision_callback_status()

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
        overview["crons"] = agents.get_crons_unread_total()
    except HTTPException as e:
        overview["crons"] = {"status": "error", "detail": e.detail}
    except Exception as e:
        overview["crons"] = {"status": "error", "detail": str(e)}

    return overview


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


if __name__ == "__main__":
    assert disks.check_jfs_mounted()
    disks.init_disks()
    reverse_tunnel.init()

    init_locale = os.environ.get("SANDBOX_INIT_LOCALE")
    disks.init_tutorial_disk(init_locale)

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
        provision.start_ready_loopback()

    uvicorn.run(app, host="0.0.0.0", port=8000)
