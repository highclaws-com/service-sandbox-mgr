import json
import os
import secrets
import subprocess
import threading
import urllib.request
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Body, HTTPException, Query

from backup import (
    existing_backup_file,
    new_backup_path,
    prune_backups,
    run_backup,
)
from disks import DISKS_DIR
from docker_utils import (
    docker_service_exec,
    restart_docker_service,
    restart_supervisor_program,
    run_concurrently,
)
from file_config import (
    HERMES_PROFILES_DIR,
    HERMES_PROFILE_STAGING_DIR,
    PROFILE_NAME_REGEX,
    cleanup_staged_profiles,
    clear_profile_remnants,
    clear_profile_tombstones,
    hermes_home,
    get_configured_connectors,
    get_configured_passwords,
    get_hermes_agent_name,
    get_hermes_agents,
    get_hermes_persona_prompts,
    get_hermes_timezone,
    reload_profile_configs,
    set_hermes_agent,
    update_connector_IMs,
    update_hermes_persona_prompt,
    update_hermes_timezone,
    update_password_managers,
    write_profile_api_server_key,
)

MAX_SANDBOX_AGENTS = int(os.environ["MAX_SANDBOX_AGENTS"])

# Event service
EVENT_API_BASE_URL = os.environ.get("EVENT_API_BASE_URL").rstrip("/")
EVENT_API_TIMEOUT_SECONDS = int(os.environ.get("EVENT_API_TIMEOUT_SECONDS", "2"))

# The core supervisor owns hermes-gateway. Its config is outside supervisorctl's
# default search paths and its socket is root-only, so restarts must pass -c and
# run as the image's default user (root).
SANDBOX_CORE_SUPERVISOR_CONF = "/etc/supervisor/core-supervisord.conf"
HERMES_GATEWAY_PROGRAM = "hermes-gateway"

router = APIRouter()


def _backup_agent_profiles():
    with agent_update_lock:
        # No need to stop the gateway: `hermes backup` only reads the agents'
        # data, and it reads each SQLite db with sqlite3.backup(), which gives
        # a clean copy even while the agents write to it.
        output = new_backup_path("/worktrees", "agents-profile")
        try:
            docker_service_exec(
                "sandbox_env", "hermes", "backup",
                "-o", output,
                user="agent",
            )
        except subprocess.CalledProcessError:
            # A failed `hermes backup` may still write an incomplete zip under
            # the normal name; drop it so it never rotates out a good zip.
            Path(DISKS_DIR, os.path.basename(output)).unlink(missing_ok=True)
            raise

        # We don't commit any delete if any backup is failed.
        prune_backups("agents")


def get_crons_unread_total():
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


def update_any_buzz_profile(profile: str):
    if not any(c["provider"] == "Buzz" for c in get_configured_connectors(profile)):
        return
    # Hermes connects to Buzz only once the key has a profile,
    # so publish the agent's display name, e.g. "Jenni". A fresh default
    # agent has no name yet: None -> "Default Assistant".
    name = get_hermes_agent_name(profile)
    home = hermes_home(profile)
    docker_service_exec("sandbox_env", "sh", "-c",
        f'set -a; . {home}/.env; buzz users set-profile --name "$0"',
        name or "Default Assistant", user="agent")


def reconcile_IM_platforms(profile: str):
    result = docker_service_exec(
        "sandbox_env", "python3", "-c",
        "import json, sys; "
        "from hermes_cli.gateway_platform_live import "
        "reconcile_running_gateway_platforms; "
        "print(json.dumps(reconcile_running_gateway_platforms(*sys.argv[1:])))",
        profile, hermes_home(profile),
        user="agent",
    )
    answer = json.loads(result.stdout)
    if answer is None or answer.get("error"):
        raise RuntimeError(f"gateway did not apply {profile}'s IMs: {answer}")


def _reload_connectors(category: str, profiles: list[dict]):
    print(f"Received reload for {category} connectors: {len(profiles)} profiles")
    try:
        for item in profiles:
            profile = item["profile_id"]
            if category == "IMs":
                update_connector_IMs(profile, item["rows"])
                update_any_buzz_profile(profile)
                reconcile_IM_platforms(profile)
            elif category == "passwords":
                update_password_managers(profile, item["rows"])
            else:
                raise NotImplementedError(f"Unsupported connector category: {category}")
    except Exception as e:
        print(f"Failed to update {category} connectors: {e}")
        raise HTTPException(
            status_code=500, detail=f"{category} connector update failed: {e}",
        )

    return {"status": "ok"}


@router.get("/api/v1/connectors")
def get_connectors(profile: str = Query(default="default")):
    """List a profile's connectors.

    Returns items:array of {provider:string, redacted_key:string}.
    """
    return {"items": get_configured_connectors(profile)}


@router.put("/api/v1/reload/connectors")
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
    """Replace connectors of the given profiles; the running agent gateway
    applies them without a restart.

    Returns status:string.
    500: config update failed, or the gateway did not apply it.
    """
    with agent_update_lock:
        return _reload_connectors("IMs", profiles)


@router.get("/api/v1/passwords")
def get_passwords(profile: str = Query(default="default")):
    """List the password managers configured for an agent.

    Returns items:array of {provider:string, redacted_key:string}.
    """
    return {"items": get_configured_passwords(profile)}


@router.put("/api/v1/reload/passwords")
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
    """Replace the password managers of the given agents; the agent's next turn
    reads them without a gateway restart.

    1Password: writes OP_SERVICE_ACCOUNT_TOKEN. Bitwarden: logs `bw` in with the
    API key inside the sandbox, unlocks it, and writes the BW_SESSION it returns.

    Returns status:string.
    500: login or config update failed.
    """
    with agent_update_lock:
        return _reload_connectors("passwords", profiles)


@router.get("/api/v1/timezone")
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


@router.post("/api/v1/reload/timezone")
def reload_timezone(payload: dict = Body(..., json_schema_extra={
    "properties": {"timezone": {"type": "string", "examples": ["Asia/Tokyo"]}},
})):
    """Set the timezone; restarts the agent gateway and browser.

    Returns status:string.
    500: update or restart failed.
    """
    with agent_update_lock:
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
    run_concurrently([
        (
            restart_supervisor_program,
            "sandbox_env", HERMES_GATEWAY_PROGRAM, SANDBOX_CORE_SUPERVISOR_CONF,
        ),
        (restart_supervisor_program, "web_browser", "chromium"),
    ])
    return {"status": "ok"}


@router.get("/api/v1/prompt/persona")
def get_persona_prompts():
    """Read the persona prompts of all profiles.

    Returns word_limit:integer, items:array of {profile_id:string, prompt:string}.
    404: a persona file not found.
    """
    try:
        return get_hermes_persona_prompts()
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Persona prompt file not found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read persona prompts: {e}")


@router.put("/api/v1/prompt/persona")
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
    with agent_update_lock:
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


@router.get("/api/v1/agents")
def list_agents():
    """List agent profiles: agents:array.

    Each has id:string, display_name:string|null, model_rid:integer|null,
    model:object|null.
    """
    return {"agents": get_hermes_agents()}


@router.post("/api/v1/voice/session")
def voice_session(sdp: str = Body(embed=True, min_length=1, max_length=262144)):
    if not any(
        a["model"] and a["model"]["provider"] == "openai-codex"
        for a in get_hermes_agents()
    ):
        raise HTTPException(403, "voice_unassigned")

    call_id = str(uuid4())
    instructions = (
        "You are the live voice agent for this sandbox. "
        "Delegate questions and tasks to the sandbox assistant. "
        "While it works, delegate every correction, addition, and stop request "
        "right away; they will steer and reach the running task. "
        "Never say a task has stopped until the assistant confirms it. "
        "Refer to the delegated sandbox assistant in the third person. "
        "When the user asks to hear a text, read the assistant's reply word for word."
    )

    session = {
        "model": "gpt-live-1.1-codex",
        "delegation": {"type": "client"},
        "instructions": instructions,
        "initial_items": [
            {
                "type": "message",
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": instructions,
                    },
                ],
            },
        ],
    }

    with closing(HTTPConnection("sandbox_model_proxy", 18790, timeout=30)) as proxy:
        proxy.request(
            "POST",
            "/realtime/calls?intent=quicksilver&architecture=avas",
            json.dumps({
                "sdp": sdp,
                "session": session,
            }),
            headers={
                "Authorization": "Bearer vk-openai-codex",
                "Content-Type": "application/json",
                "User-Agent": "HermesAgent/1.0",
                "originator": "hermes-agent",
                "OpenAI-Alpha": "quicksilver=v2",
                "session-id": call_id,
                "thread-id": call_id,
                "x-session-id": call_id,
            },
        )

        with proxy.getresponse() as response:
            if response.status == 429:
                raise HTTPException(429, "voice_limit")
            if response.status in (401, 403):
                raise HTTPException(403, "voice_denied")

            answer = response.read(262144)
            if not 200 <= response.status < 300 or not answer.startswith(b"v=0"):
                raise HTTPException(502, "voice_failed")

            return {"sdp": answer.decode()}


# Serializes agent updates so fixed staging directories have one writer.
agent_update_lock = threading.RLock()


@router.put("/api/v1/reload/agents")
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
                "api_mode": {"type": "string", "default": "chat_completions",
                    "enum": ["chat_completions", "codex_responses"]},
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
    with agent_update_lock:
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
        old_profile_ids = {agent["id"] for agent in get_hermes_agents()}
        for agent in agents:
            profile_id = agent["id"]
            display_name = agent.get("display_name")
            if profile_id not in old_profile_ids:
                staged_profiles.append(profile_id)
                _provision_profile(profile_id)
            set_hermes_agent(profile_id, display_name, agent.get("model_rid"))

        for profile in old_profile_ids - new_profile_ids:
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

        for profile_id in new_profile_ids:
            update_any_buzz_profile(profile_id)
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


@router.put("/api/v1/agents/backup")
def backup_agent_profiles():
    """Back up all agent profiles to a zip in the worktrees root, and delete
    older agent backups so that only the newest `retention` remain; see
    /api/v1/agents/auto-backup.

    Returns status:string. 202: the backup is still running after
    BACKUP_REPLY_WAIT_SECONDS; it continues, so check /worktrees for the new
    zip later.
    409: a previous agent backup is still running.
    """
    return run_backup("agents", _backup_agent_profiles)


@router.put("/api/v1/agents/restore")
def restore_agent_profiles(name: str = Body(embed=True)):
    """Restore all agent profiles from the backup zip `name` in the worktrees
    root.

    The restore removes every agent's model and messaging apps, and the user
    sets them again in the UI. The agents are stopped while the restore runs,
    so the calling agent's turn ends. The agent should therefore tell the
    user before calling.
    Returns status:string. 404: the backup zip does not exist.
    """
    with agent_update_lock:
        return _restore_agent_profiles(name)


def _restore_agent_profiles(name: str):
    if not existing_backup_file(name):
        raise HTTPException(status_code=404, detail="Backup not found")
    # Stop the gateway to prevent concurrent writes while restoring state.db.
    # `hermes import` neither stops it nor, inside a container, restarts it;
    # Start it only after clearing every restored profile's IM connectors.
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
    for agent in agents:
        update_connector_IMs(agent["id"], [])
    docker_service_exec(
        "sandbox_env", "supervisorctl", "-c", SANDBOX_CORE_SUPERVISOR_CONF,
        "start", HERMES_GATEWAY_PROGRAM,
    )
    return {"status": "ok"}
