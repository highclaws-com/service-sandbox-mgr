import json
import os
import random
import secrets
import shutil
import subprocess
import traceback
import zipfile
from pathlib import Path

import psycopg
from fastapi import APIRouter, Body, HTTPException
from psycopg import sql

from backup import (
    PARTIAL_BACKUP_PREFIX,
    existing_backup_file,
    new_backup_path,
    recent_backups,
    run_backup,
)
from disks import DISKS_DIR, is_valid_disk_name
from docker_utils import docker_containers
from file_config import NO_AUTO_BACKUP_MARKERS, ensure_agent_owned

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

DATABASES_AUTO_BACKUP_INTERVAL_SECONDS = 3 * 3600
DATABASES_BACKUP_RETENTION = 3

router = APIRouter()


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


def _add_custom_db(db_name, username, password):
    _create_scoped_db(db_name, username, password)

    # Insert into credentials table
    with _get_db_connection(autocommit=True) as conn:
        conn.execute(
            'INSERT INTO "CustomDatabase" (username, db_name, password) VALUES (%s, %s, %s)',
            (username, db_name, password)
        )


def _drop_custom_db(db_name, username):
    # Drop DB and User (requires autocommit)
    with _get_db_connection(autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))
        conn.execute(sql.SQL("DROP USER IF EXISTS {}").format(sql.Identifier(username)))

    # Delete from credentials table
    with _get_db_connection(autocommit=True) as conn:
        conn.execute('DELETE FROM "CustomDatabase" WHERE db_name = %s', (db_name,))


def init_db():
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


def _backup_databases():
    with _get_db_connection() as conn:
        rows = conn.execute(
            'SELECT db_name, username, password FROM "CustomDatabase" ORDER BY id'
        ).fetchall()
    if not rows:
        return

    backup = new_backup_path(DISKS_DIR, "databases")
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


def schedule_databases_backup(shutdown_event):
    while not shutdown_event.wait(
        DATABASES_AUTO_BACKUP_INTERVAL_SECONDS + random.uniform(60, 300),
    ):
        if os.path.exists(NO_AUTO_BACKUP_MARKERS["databases"]):
            continue
        try:
            backup_databases()
        except Exception:
            traceback.print_exc()


@router.post("/api/v1/db/{name}")
def create_user_db(name: str):
    """Create database db_{name} with its own user.

    Returns status, username, db_name, password, db_host (strings), db_port:integer.
    400: invalid name. 403: database limit reached. 409: database already exists.
    """
    if not DB_PASSWORD:
        raise HTTPException(status_code=500, detail="Database credentials not configured in manager")

    if not is_valid_disk_name(name):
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
        _add_custom_db(db_name, username, password)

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


@router.delete("/api/v1/db/{name}")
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

        _drop_custom_db(db_name, username)

        return {"status": "ok", "db_name": db_name}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/api/v1/db")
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


@router.put("/api/v1/databases/backup")
def backup_databases():
    """Back up all user databases to a zip in the worktrees root, and delete
    older database backups so that only the newest 3 remain. Without user
    databases, no zip is written.

    Returns status:string. 202: the backup is still running after
    BACKUP_REPLY_WAIT_SECONDS; it continues, so check /worktrees for the new
    zip later.
    409: a previous database backup is still running.
    """
    return run_backup("databases", _backup_databases)


@router.put("/api/v1/databases/restore")
def restore_databases(name: str = Body(embed=True)):
    """Delete every user database, then recreate every database in the backup
    zip `name` in the worktrees root, with the database name, username, and
    password saved in the zip.

    Returns status:string. 404: the backup zip does not exist.
    """
    if not (backup := existing_backup_file(name)):
        raise HTTPException(status_code=404, detail="Backup not found")
    container = docker_containers("db")[0]
    with zipfile.ZipFile(backup) as zf:
        with _get_db_connection() as conn:
            rows = conn.execute(
                'SELECT db_name, username FROM "CustomDatabase"'
            ).fetchall()
        for db_name, username in rows:
            _drop_custom_db(db_name, username)
        for db in json.loads(zf.read("manifest.json")):
            _add_custom_db(db["db_name"], db["username"], db["password"])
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
