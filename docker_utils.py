import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from fastapi import HTTPException


DOCKER_SERVICE_HEAL_MAX_RETRIES = 3
DOCKER_SERVICE_HEAL_RETRY_SECONDS = 5


def docker_containers(service=None, *, include_stopped=False, project=None):
    command = ["docker", "ps", "-aq" if include_stopped else "-q"]
    for label, value in (("service", service), ("project", project)):
        if value is not None:
            command += ["--filter", f"label=com.docker.compose.{label}={value}"]
    return subprocess.run(
        command, capture_output=True, text=True, check=True,
    ).stdout.split()


def docker_service_exec(service, *args, user=None, secrets=None, timeout=None):
    """Pass secret values through environments rather than command-line arguments."""
    containers = docker_containers(service)
    if not containers:
        raise RuntimeError(f"No running containers found for service {service}")
    command = ["docker", "exec"]
    if user is not None:
        command += ["-u", user]
    # `docker exec -e NAME` copies NAME from the docker client's environment.
    for name in secrets or {}:
        command += ["-e", name]
    try:
        return subprocess.run(
            [*command, containers[0], *args],
            capture_output=True, text=True, check=True,
            timeout=timeout,
            env={**os.environ, **secrets} if secrets else None,
        )
    except subprocess.CalledProcessError as exc:
        for output in (exc.stdout, exc.stderr):
            if output:
                print(output, file=sys.stderr, end="", flush=True)
        raise


def publish_buzz_profile(profile, name):
    # Hermes connects to Buzz only once the key has a profile,
    # so publish the agent's display name, e.g. "Jenni". A fresh default
    # agent has no name yet: None -> "Default Assistant".
    home = "/home/agent/.hermes" + ("" if profile == "default" else f"/profiles/{profile}")
    docker_service_exec("sandbox_env", "sh", "-c",
        f'set -a; . {home}/.env; buzz users set-profile --name "$0"',
        name or "Default Assistant", user="agent")


# Runs as the agent inside sandbox_env. Secrets arrive only as env vars
# (BW_CLIENTID, BW_CLIENTSECRET, BW_PASSWORD); the session key is the only stdout.
# Re-running is safe: it always logs out first (bw only changes server while logged out),
# so a new account or server never mixes with the previous one.
_BITWARDEN_LOGIN_SCRIPT = r'''
set -eu
mkdir -p "$BITWARDENCLI_APPDATA_DIR"
chmod 700 "$BITWARDENCLI_APPDATA_DIR"
bw logout --nointeraction >/dev/null 2>&1 || true
bw config server "${BW_SERVER_URL:-https://vault.bitwarden.com}" --nointeraction >/dev/null
bw login --apikey --nointeraction >/dev/null
bw unlock --passwordenv BW_PASSWORD --raw --nointeraction
'''


def bitwarden_session(appdata: str, key: dict) -> str:
    proc = docker_service_exec(
        "sandbox_env",
        "env", f"BITWARDENCLI_APPDATA_DIR={appdata}",
        f"BW_SERVER_URL={str(key.get('server_url') or '').strip()}",
        "sh", "-c", _BITWARDEN_LOGIN_SCRIPT,
        secrets={
            "BW_CLIENTID": str(key.get("client_id") or ""),
            "BW_CLIENTSECRET": str(key.get("client_secret") or ""),
            "BW_PASSWORD": str(key.get("master_password") or ""),
        },
        user="agent", timeout=150,
    )
    session = proc.stdout.strip().splitlines()[-1].strip() if proc.stdout.strip() else ""
    if not session:
        raise RuntimeError("Bitwarden unlock returned no session key")
    return session


def _get_docker_project():
    manager = json.loads(subprocess.run(
        [
            "docker", "container", "inspect", os.environ["HOSTNAME"],
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout)[0]
    project = manager["Config"]["Labels"].get("com.docker.compose.project")
    if not project:
        raise RuntimeError("Could not determine the Docker Compose project")
    return project


def get_env_image():
    container_ids = docker_containers(
        "sandbox_env", include_stopped=True, project=_get_docker_project(),
    )
    if not container_ids:
        raise RuntimeError("No containers found for service sandbox_env")
    return subprocess.run(
        [
            "docker", "container", "inspect", container_ids[0],
            "--format", "{{.Image}}",
        ],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def _get_exited_docker_services() -> set[str]:
    project = _get_docker_project()

    container_ids = docker_containers(include_stopped=True, project=project)
    if not container_ids:
        return set()

    containers = json.loads(subprocess.run(
        ["docker", "container", "inspect", *container_ids],
        capture_output=True,
        text=True,
        check=True,
    ).stdout)

    exited_services = set()
    for container in containers:
        service_name = container["Config"]["Labels"].get("com.docker.compose.service")
        status = container["State"]["Status"]
        restart_policy = container["HostConfig"]["RestartPolicy"]["Name"]
        if service_name and restart_policy == "always" and status == "exited":
            exited_services.add(service_name)
    return exited_services


def is_docker_service_stopped(service_name: str) -> bool:
    """Whether the Compose service currently has no running containers."""
    try:
        return not docker_containers(service_name)
    except subprocess.CalledProcessError:
        # On doubt, let the caller probe the service directly.
        return False


def restart_docker_service(
    service_name: str, stop_only: bool = False, start_only: bool = False,
):
    action = "stop" if stop_only else ("start" if start_only else "restart")
    print(f"{action.capitalize()}ing docker service: {service_name}")
    try:
        container_ids = docker_containers(service_name, include_stopped=True)

        if not container_ids:
            err_msg = f"No containers found for service {service_name}!"
            print(err_msg)
            raise HTTPException(status_code=500, detail=err_msg)

        for cid in container_ids:
            cmd = ["docker", action, cid]
            subprocess.run(cmd, check=True)
            print(f"Successfully {action}ed container {cid} ({service_name}).")

    except subprocess.CalledProcessError as e:
        err_msg = f"Failed to {action} {service_name}: {e}"
        print(err_msg)
        raise HTTPException(status_code=500, detail=err_msg)


def restart_supervisor_program(
    service_name: str, program_name: str, config: str = None,
):
    print(f"Restarting supervisor program: {service_name}/{program_name}")
    try:
        container_ids = docker_containers(service_name)

        if not container_ids:
            err_msg = f"No running containers found for service {service_name}!"
            print(err_msg)
            raise HTTPException(status_code=500, detail=err_msg)

        for cid in container_ids:
            cmd = ["docker", "exec", cid, "supervisorctl"]
            if config:
                cmd += ["-c", config]
            subprocess.run([*cmd, "restart", program_name], check=True)
            print(
                f"Successfully restarted supervisor program {program_name} "
                f"in container {cid} ({service_name})."
            )

    except subprocess.CalledProcessError as e:
        err_msg = f"Failed to restart {service_name}/{program_name}: {e}"
        print(err_msg)
        raise HTTPException(status_code=500, detail=err_msg)


def recover_stopped_docker_services_on_reboot(shutdown_event):
    """Recover restartable services found stopped when sandbox_mgr starts.

    After a host reboot, Docker may try to start Compose containers before its
    Swarm overlay networks have been restored. ``restart: always`` does not
    retry this container-start failure, so retry starting those stopped
    services after the manager is running and the overlay networks are available.
    """
    try:
        pending_services = _get_exited_docker_services()
    except Exception as e:
        print(f"Failed to discover stopped docker services: {e}")
        return

    # Docker starts here do not follow Compose dependency order. For example,
    # proxy or devtool_proxy may fail until the container whose network
    # namespace it shares has started, then succeed on the next retry round.
    for attempt in range(1, DOCKER_SERVICE_HEAL_MAX_RETRIES + 1):
        for docker_service in sorted(pending_services):
            try:
                restart_docker_service(docker_service, start_only=True)
                pending_services.remove(docker_service)
            except Exception as e:
                print(
                    f"Failed to recover docker service {docker_service} "
                    f"(attempt {attempt}/{DOCKER_SERVICE_HEAL_MAX_RETRIES}): {e}"
                )

        if not pending_services:
            break
        if shutdown_event.wait(DOCKER_SERVICE_HEAL_RETRY_SECONDS):
            break


def run_concurrently(tasks):
    if not tasks:
        return

    with ThreadPoolExecutor(max_workers=len(tasks)) as executor:
        futures = [
            executor.submit(task[0], *task[1:])
            for task in tasks
        ]
        for future in futures:
            future.result()
