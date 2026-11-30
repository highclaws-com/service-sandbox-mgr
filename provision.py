import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from agents import restore_agent_profiles
from backup import recent_backups
from browser import restore_browser_profile
from databases import restore_databases
from file_config import (
    PROVISION_CALLBACK_MARKER,
    get_hermes_agents,
    provision_callback_completed,
)

# Records whether the provision callback failed in the current process and why.
provision_callback_error = None
# The initial backup restore and provision callback, while it runs.
ready_loopback_thread = None


def get_provision_callback_status():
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
                restore_agent_profiles(backups[0]["name"])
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


def start_ready_loopback():
    global ready_loopback_thread
    # Do not run this synchronously: _ready_loopback() waits for Uvicorn's
    # /ready endpoint before notifying the control plane, whose reload job
    # calls back into this manager's /api/v1/reload/agents endpoint.
    ready_loopback_thread = threading.Thread(
        target=_ready_loopback,
        args=(_get_initial_agents(),),
        daemon=True
    )
    ready_loopback_thread.start()
