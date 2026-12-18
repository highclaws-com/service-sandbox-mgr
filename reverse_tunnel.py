import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

from fastapi import APIRouter, Body, HTTPException

from docker_utils import docker_service_exec


# Reverse SSH keys: host.key, client.<port>.<name>.key and authorized_keys.tunnel<port>.
REVERSE_SSH_DIR = Path(os.environ["REVERSE_SSH_DIR"])
CLIENT_PORTS = range(2222, 2232)
NAME_REGEX = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
KEY_FILE_REGEX = re.compile(rf"client\.(\d+)\.({NAME_REGEX.pattern})\.key")

router = APIRouter()
lock = threading.Lock()


def _new_key(path):
    # Generated next to path and moved over it in one step, so a crash leaves
    # the old key or the new one. Only the private key is kept.
    with tempfile.TemporaryDirectory(dir=REVERSE_SSH_DIR) as tmp:
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "rsa", "-b", "3072", "-N", "", "-f", f"{tmp}/key"],
            check=True,
        )
        os.replace(f"{tmp}/key", path)


def _public_key(path):
    return subprocess.run(
        ["ssh-keygen", "-y", "-f", path],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def init():
    if not (REVERSE_SSH_DIR / "host.key").exists():
        _new_key(REVERSE_SSH_DIR / "host.key")


def _key_path(name, port):
    return REVERSE_SSH_DIR / f"client.{port}.{name}.key"


def _clients_from_key_files(name=None):
    clients = {}
    for path in sorted(REVERSE_SSH_DIR.iterdir()):
        match = KEY_FILE_REGEX.fullmatch(path.name)
        if match:
            client, port = match[2], int(match[1])
            clients[client] = port
    if name is not None and name not in clients:
        raise HTTPException(status_code=404, detail=f"No such client: {name}")
    return clients


def _authorized_keys_path(port):
    return REVERSE_SSH_DIR / f"authorized_keys.tunnel{port}"


def _write_authorized_keys(name, port):
    path = _authorized_keys_path(port)
    tmp = path.with_name(f".{path.name}.tmp")
    # Each key may only listen on its own port
    tmp.write_text(
        f'restrict,port-forwarding,permitlisten="127.0.0.1:{port}" '
        f"{_public_key(_key_path(name, port))}\n"
    )
    os.replace(tmp, path)


def _drop_session(port):
    # Kill tunnel sessions, which leave sshd's process group.
    # pkill returns 1 when there are no matching sessions.
    docker_service_exec(
        "sandbox_env", "sh", "-c",
        f'pkill -KILL -u tunnel{port} || test "$?" -eq 1',
        user="root",
    )


def _listening_ports():
    ports = set()
    for line in docker_service_exec(
        "sandbox_env", "ss", "-Htln", "src", "127.0.0.1",
    ).stdout.splitlines():
        # e.g. "LISTEN 0 128 127.0.0.1:2222 0.0.0.0:*" -> 2222
        ports.add(int(line.split()[3].rpartition(":")[2]))
    return ports


def _key_response(name, port):
    return {"status": "ok", "key": {
        "key": _key_path(name, port).read_text(),
        "host_key": _public_key(REVERSE_SSH_DIR / "host.key"),
        "port": port,
    }}


@router.get("/api/v1/ssh/clients")
def list_ssh_clients():
    ports = _listening_ports()
    return {"status": "ok", "clients": [
        {"name": name, "port": port, "connected": port in ports}
        for name, port in _clients_from_key_files().items()
    ]}


@router.post("/api/v1/ssh/clients")
def add_ssh_client(name: str = Body(embed=True)):
    if not NAME_REGEX.fullmatch(name):
        raise HTTPException(status_code=400, detail=f"Invalid client name: {name}")
    with lock:
        clients = _clients_from_key_files()
        if name in clients:
            port = clients[name]
        else:
            used = set(clients.values())
            port = next((p for p in CLIENT_PORTS if p not in used), None)
            if port is None:
                raise HTTPException(status_code=409, detail="No free client port.")
            _new_key(_key_path(name, port))
        _write_authorized_keys(name, port)
        return _key_response(name, port)


@router.post("/api/v1/ssh/clients/{name}/key")
def rotate_ssh_key(name: str):
    """Rotate the reverse tunnel key and drop any active tunnel sessions.
    Returns the client private key and tunnel server public host key as JSON.
    """
    with lock:
        port = _clients_from_key_files(name)[name]
        _new_key(_key_path(name, port))
        _write_authorized_keys(name, port)
        _drop_session(port)
        return _key_response(name, port)


@router.delete("/api/v1/ssh/clients/{name}")
def remove_ssh_client(name: str):
    with lock:
        port = _clients_from_key_files(name)[name]
        _authorized_keys_path(port).unlink(missing_ok=True)
        _drop_session(port)
        # The key file goes last, so a retry after a crash still finds the client.
        _key_path(name, port).unlink()
    return {"status": "ok"}
