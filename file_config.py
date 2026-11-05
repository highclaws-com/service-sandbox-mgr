import ipaddress
import json
import os
import re
import shutil
import subprocess
import urllib.request
import yaml
import tomlkit
from contextlib import contextmanager
from fastapi import HTTPException

from docker_utils import bitwarden_session, publish_buzz_profile

AGENT_UID = int(os.environ.get("AGENT_UID", "1000"))
AGENT_GID = int(os.environ.get("AGENT_GID", "1000"))
HOST_SECRETS_DIR = os.environ.get("HOST_SECRETS_DIR", "/host_secrets")
CLAWSHELL_CONFIG_PATH = "/host_config/clawshell.toml"
HERMES_DIR = "/host_config/hermes"
MODEL_PROXY_STATS_FILE = os.environ.get("MODEL_PROXY_STATS_FILE", "/mnt/clawshell/stats.json")
MODEL_PROXY_HISTORY_FILE = os.environ.get("MODEL_PROXY_HISTORY_FILE", "/mnt/clawshell/history.json")

# Records whether the provision callback has ever completed successfully.
PROVISION_CALLBACK_MARKER = os.environ.get(
    "PROVISION_CALLBACK_MARKER", f"{HERMES_DIR}/provision_callback_completed",
)

# Exists only when the user turned off scheduled agent profile backups.
HERMES_PROFILES_NO_AUTO_BACKUP_MARKER = os.path.join(
    HERMES_DIR, "profiles_no_auto_backup",
)

BROWSER_EGRESS_CONFIG_FILE = os.environ.get(
    "BROWSER_EGRESS_CONFIG_FILE", "/mnt/browser_egress/wg_ip"
)
BROWSER_TIMEZONE_CONFIG_FILE = os.environ.get(
    "BROWSER_TIMEZONE_CONFIG_FILE", "/mnt/browser_egress/timezone"
)
MODEL_PROXY_HISTORY_SCHEMA = {
    "input_tokens": 0,
    "output_tokens": 0,
}
CODEX_PATH = os.path.join(HOST_SECRETS_DIR, "codex.json")
HERMES_PROFILES_DIR = os.path.join(HERMES_DIR, "profiles")
HERMES_PROFILE_STAGING_DIR = os.path.join(HERMES_DIR, "profile-staging")
PROFILE_NAME_REGEX = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MAX_PERSONA_PROMPT_WORDS = 800
WORD_REGEX = re.compile(
    r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uac00-\ud7af]|[A-Za-z0-9_]+(?:[-'][A-Za-z0-9_]+)*"
)

HERMES_PERSONA_NAME_PREFIX = "Your initial profile name is: "
HERMES_PERSONA_PROMPT_SUFFIX = """
**Important**:
- Hermes is the underlying runtime/tooling platform, not your persona or identity;
- Your name is defined by the prompt above (if you see two, the last one takes effect);
- If your user asks for your name, this "name" is what you should answer with.
""".strip()


def ensure_agent_owned(path, recursive=False):
    if not isinstance(path, int) and not os.path.exists(path):
        with open(path, "a"):
            pass
    if recursive and os.path.isdir(path):
        subprocess.run(
            ["chown", "-R", f"{AGENT_UID}:{AGENT_GID}", path], check=True,
        )
    else:
        os.chown(path, AGENT_UID, AGENT_GID)


def _get_hermes_path(profile: str, filename: str) -> str:
    assert filename in {"config.yaml", ".env", "SOUL.md", "profile.yaml"}, filename
    if not PROFILE_NAME_REGEX.fullmatch(profile):
        raise ValueError("Invalid agent name")
    if profile != "default":
        profile_dir = os.path.join(HERMES_PROFILES_DIR, profile)
        if not os.path.isdir(profile_dir):
            profile_dir = os.path.join(
                HERMES_PROFILE_STAGING_DIR, profile, "profiles", profile,
            )
        return os.path.join(profile_dir, filename)
    return os.path.join(HERMES_DIR, filename)


def get_hermes_agent_name(profile: str) -> str | None:
    profile_yaml = _get_hermes_path(profile, "profile.yaml")
    if os.path.exists(profile_yaml):
        try:
            with open(profile_yaml, "r", encoding="utf-8") as f:
                return (yaml.safe_load(f) or {}).get("display_name")
        except Exception:
            pass
    return None


def _get_hermes_agent_model(profile: str) -> dict | None:
    # A profile's config.yaml contains its active model, alongside other Hermes
    # settings: model: {default: openai/gpt-5, api_key: vk-profile-default,
    # source_provider: openrouter}
    with open(_get_hermes_path(profile, "config.yaml"), "r") as f:
        model_cfg = (yaml.safe_load(f) or {}).get("model", {})

    model_id = model_cfg.get("default", "unset")
    if model_id == "unset":
        return None
    return {
        "provider": model_cfg.get("source_provider"),
        "model_id": model_id,
        "context_length": model_cfg.get("context_length"),
    }


def get_hermes_agents() -> list[dict]:
    profiles = ["default"]
    for entry_name in sorted(os.listdir(HERMES_PROFILES_DIR)):
        profile_dir = os.path.join(HERMES_PROFILES_DIR, entry_name)
        profile_meta = os.path.join(profile_dir, "profile.yaml")
        if os.path.isdir(profile_dir) and os.path.isfile(profile_meta):
            profiles.append(entry_name)

    agents = []
    for profile in profiles:
        try:
            with open(_get_hermes_path(profile, "profile.yaml"), "r") as f:
                meta = yaml.safe_load(f) or {}
        except FileNotFoundError:
            meta = {}
        agents.append({
            "id": profile,
            "display_name": meta.get("display_name"),
            "model_rid": meta.get("model_rid"),
            "model": _get_hermes_agent_model(profile),
        })
    return agents


@contextmanager
def save_and_restore_hermes_config():
    with open(_get_hermes_path("default", "config.yaml"), "r") as f:
        config = f.read()
    yield
    # Overwrite config.yaml of every agent, e.g. after a restore:
    # profiles/foo/config.yaml from the backup -> `config`.
    for agent in get_hermes_agents():
        with open(_get_hermes_path(agent["id"], "config.yaml"), "w") as f:
            ensure_agent_owned(f.fileno())
            f.write(config)


def set_hermes_agent(profile: str, display_name: str | None, model_rid: int | None):
    with open(_get_hermes_path(profile, "profile.yaml"), "w", encoding="utf-8") as f:
        ensure_agent_owned(f.fileno())
        yaml.safe_dump({
            "display_name": display_name,
            "model_rid": model_rid,
        }, f, sort_keys=False)

    soul_path = _get_hermes_path(profile, "SOUL.md")
    if os.path.exists(soul_path):
        with open(soul_path, "r", encoding="utf-8") as f:
            content = f.read()

        if content.startswith(HERMES_PERSONA_NAME_PREFIX):
            content = content.split("\n", 1)[-1].lstrip()

        if display_name:
            content = f"{HERMES_PERSONA_NAME_PREFIX}{display_name}\n\n{content}"

        with open(soul_path, "w", encoding="utf-8") as f:
            ensure_agent_owned(f.fileno())
            f.write(content)


def write_profile_api_server_key(profile: str):
    # Hermes resolves each profile's API_SERVER_KEY from that profile's own .env.
    with open(_get_hermes_path(profile, ".env"), "a") as f:
        ensure_agent_owned(f.fileno())
        f.write(f"\nAPI_SERVER_KEY={os.environ['HERMES_API_KEY']}\n")


def cleanup_staged_profiles(profile_ids: list[str]):
    for profile_id in profile_ids:
        profile_dir = os.path.join(HERMES_PROFILE_STAGING_DIR, profile_id)
        if os.path.isdir(profile_dir):
            shutil.rmtree(profile_dir)


def clear_profile_tombstones(profile_id: str | None = None):
    deleted = os.path.join(HERMES_PROFILES_DIR, ".deleted")
    if profile_id is None:
        shutil.rmtree(deleted, ignore_errors=True)
    else:
        deleted = os.path.join(deleted, profile_id)
        if os.path.exists(deleted):
            os.unlink(deleted)


def clear_profile_remnants(profile_id: str):
    """Remove tombstone and leftover directory left by hermes profile delete.

    /host_config/hermes/profiles/.deleted/foo -> gone (else Hermes treats foo as deleted)
    /host_config/hermes/profiles/foo/         -> gone (else os.rename fails)
    """
    clear_profile_tombstones(profile_id)
    shutil.rmtree(
        os.path.join(HERMES_PROFILES_DIR, profile_id), ignore_errors=True,
    )


def provision_callback_completed(completed=False):
    if completed:
        ensure_agent_owned(PROVISION_CALLBACK_MARKER)
    return os.path.exists(PROVISION_CALLBACK_MARKER)


def _count_persona_prompt_words(prompt: str) -> int:
    return len(WORD_REGEX.findall(prompt))


def get_browser_egress() -> dict:
    try:
        with open(BROWSER_EGRESS_CONFIG_FILE, "r", encoding="utf-8") as f:
            wg_ip = f.read().strip()
    except FileNotFoundError:
        wg_ip = ""

    return {"enabled": bool(wg_ip), "wg_ip": wg_ip or None}


def set_browser_egress(wg_ip: str | None) -> dict:
    if wg_ip is None:
        try:
            os.remove(BROWSER_EGRESS_CONFIG_FILE)
        except FileNotFoundError:
            pass
        return get_browser_egress()

    safe_wg_ip = ipaddress.ip_address(wg_ip)
    os.makedirs(os.path.dirname(BROWSER_EGRESS_CONFIG_FILE), exist_ok=True)
    with open(BROWSER_EGRESS_CONFIG_FILE, "w", encoding="utf-8") as f:
        f.write(f"{safe_wg_ip}\n")
    return get_browser_egress()


def get_hermes_persona_prompt(profile: str = "default") -> dict:
    with open(_get_hermes_path(profile, "SOUL.md"), "r", encoding="utf-8") as f:
        prompt = f.read()

    if prompt.startswith(HERMES_PERSONA_NAME_PREFIX):
        prompt = prompt.split("\n", 1)[-1].lstrip()

    prompt = prompt.strip()
    if prompt.endswith(HERMES_PERSONA_PROMPT_SUFFIX):
        prompt = prompt[:-len(HERMES_PERSONA_PROMPT_SUFFIX)].strip()

    return {
        "prompt": prompt,
        "word_count": _count_persona_prompt_words(prompt),
        "word_limit": MAX_PERSONA_PROMPT_WORDS,
    }


def update_hermes_persona_prompt(prompt: str, profile: str = "default") -> dict:
    prompt = prompt.strip()
    if not prompt:
        raise ValueError("Persona prompt cannot be empty")

    word_count = _count_persona_prompt_words(prompt)
    if word_count > MAX_PERSONA_PROMPT_WORDS:
        raise ValueError("Persona prompt exceeds word limit")

    prompt = f"{prompt}\n\n{HERMES_PERSONA_PROMPT_SUFFIX}"
    if display_name := get_hermes_agent_name(profile):
        prompt = f"{HERMES_PERSONA_NAME_PREFIX}{display_name}\n\n{prompt}"

    with open(_get_hermes_path(profile, "SOUL.md"), "w", encoding="utf-8") as f:
        ensure_agent_owned(f.fileno())
        f.write(prompt)
        if not prompt.endswith("\n"):
            f.write("\n")

    return {
        "word_count": word_count,
        "word_limit": MAX_PERSONA_PROMPT_WORDS,
    }


def _reload_model_oauth_codex(key_obj: dict):
    # Clawshell uses one shared Codex credential file, so OAuth Codex accounts
    # cannot be isolated per profile; the last configured account takes effect.
    # This is acceptable for now because OAuth Codex has very limited use here.
    with open(CODEX_PATH, "w") as f:
        json.dump(key_obj, f, indent=2)


def _rebuild_profile_model_proxy_keys(profile_models: list[tuple[str, dict]]):
    with open(CLAWSHELL_CONFIG_PATH, "r") as f:
        content = f.read()

    toml_data = tomlkit.loads(content)
    keys = toml_data.get("keys", [])
    upstream = toml_data["upstream"]

    for key in list(upstream):
        if key.endswith("_custom_base_url"):
            del upstream[key]

    # Index provider routing from the remaining static templates.
    provider_templates = {
        key_cfg.get("virtual_key"): key_cfg.get("provider")
        for key_cfg in keys
    }

    begin = "# BEGIN PROFILE KEYS\n"
    end = "# END PROFILE KEYS\n"

    profile_blocks = []
    for profile, model in profile_models:
        if model is None or model.get("auth_method", "token") == "oauth_codex":
            continue

        upstream_overwrite = model.get("upstream_overwrite")
        if upstream_overwrite is not None:
            protocol, base_url = upstream_overwrite.split(":", 1)
            upstream_key = f"profile_{profile}_custom_base_url"
            # Clawshell appends the request path (e.g. "/v1/chat/completions")
            # verbatim, so a trailing slash would produce "//v1/...".
            upstream[upstream_key] = base_url.strip().rstrip("/")
            proxy_provider = f"{protocol}:{upstream_key}"
        else:
            provider = model["provider"]
            proxy_provider = provider_templates.get(f"vk-{provider}")
            if proxy_provider is None:
                raise ValueError(f"Missing Clawshell provider template: {provider}")

        # Give each profile its own virtual key so credentials cannot overwrite
        # each other when multiple profiles use the same provider.
        profile_blocks.append(
            f"[[keys]]\n"
            f'virtual_key = "vk-profile-{profile}"\n'
            f'real_key = "{model["key"]["key"]}"\n'
            f'provider = "{proxy_provider}"\n\n'
        )

    content = tomlkit.dumps(toml_data)
    before, rest = content.split(begin, 1)
    _, after = rest.split(end, 1)
    content = before + begin + "".join(profile_blocks) + end + after

    with open(CLAWSHELL_CONFIG_PATH, "w") as f:
        f.write(content)


def _get_model_proxy_stats():
    stats = {
        "requests_total": 0,
        "prompt_tokens_total": 0,
        "completion_tokens_total": 0,
    }
    if os.path.exists(MODEL_PROXY_STATS_FILE):
        with open(MODEL_PROXY_STATS_FILE, "r") as f:
            stats = json.load(f)
    return stats


def get_model_proxy_history():
    stats = _get_model_proxy_stats()
    history = MODEL_PROXY_HISTORY_SCHEMA.copy()
    if os.path.exists(MODEL_PROXY_HISTORY_FILE):
        try:
            with open(MODEL_PROXY_HISTORY_FILE, "r") as f:
                history = json.load(f)
        except (OSError, ValueError):
            print(f"[WARNING] model history file unreadable, reset to default")
            history = MODEL_PROXY_HISTORY_SCHEMA.copy()

    history["input_tokens"] += stats["prompt_tokens_total"]
    history["output_tokens"] += stats["completion_tokens_total"]

    return {
        **stats,
        "total_tokens_used": (
            history["input_tokens"] + history["output_tokens"]
        ),
        "history": history,
    }


def flush_model_proxy_history():
    history = get_model_proxy_history()["history"]
    with open(MODEL_PROXY_HISTORY_FILE, "w") as f:
        json.dump(history, f, indent=2)

    # Reset clawshell's global counters.
    if os.path.exists(MODEL_PROXY_STATS_FILE):
        os.remove(MODEL_PROXY_STATS_FILE)


def _lookup_model_context_len(provider, model_id):
    if not provider or not model_id or model_id == "unset":
        return None
    try:
        req = urllib.request.Request(
            os.environ["MODEL_CONTEXT_URL"],
            headers={"User-Agent": "curl/8.5.0"},
        )
        with urllib.request.urlopen(req, timeout=4) as resp:
            registry = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"[WARNING] model context unavailable: {e}")
        return None
    # "minimax/minimax-m2.5:free" -> "minimax-m2.5"
    model_id = model_id.split(":", 1)[0].rsplit("/", 1)[-1].lower()
    bucket = registry.get(provider, {})
    if model_id in bucket:
        return bucket[model_id]
    # Best effort: longest stored ID that is a prefix of the query.
    # "gemini-3.8-flash-high" -> "gemini-3.8-flash".
    return next(
        (bucket[key] for key in sorted(bucket, key=len, reverse=True)
         if model_id.startswith(key)),
        None,
    )


def _set_model_context_len(yaml_data, provider, model_id):
    context_length = _lookup_model_context_len(provider, model_id)

    model_cfg = yaml_data.get("model") or {}
    model_cfg["context_length"] = context_length
    yaml_data["model"] = model_cfg

    auxiliary_cfg = yaml_data.get("auxiliary") or {}
    compression_cfg = auxiliary_cfg.get("compression") or {}
    compression_cfg["context_length"] = context_length
    auxiliary_cfg["compression"] = compression_cfg
    yaml_data["auxiliary"] = auxiliary_cfg


def _reload_hermes_yaml(
    model_id: str = "unset",
    virtual_key_name: str = "unset",
    provider: str = None,
    profile: str = "default",
):
    path = _get_hermes_path(profile, "config.yaml")
    with open(path, "r") as f:
        yaml_data = yaml.safe_load(f) or {}

    model_cfg = yaml_data.get("model") or {}
    model_cfg["default"] = model_id
    model_cfg["api_key"] = virtual_key_name
    # Hermes uses "custom" for the proxy, so retain the upstream provider for
    # agent metadata.
    if provider:
        model_cfg["source_provider"] = provider
    else:
        model_cfg.pop("source_provider", None)
    yaml_data["model"] = model_cfg
    # A new profile's image config has no sandbox timezone, so copy it from the default agent.
    # If this is the default agent, the value stays the same.
    yaml_data["timezone"] = get_hermes_timezone()["timezone"]
    _set_model_context_len(yaml_data, provider, model_id)

    with open(path, "w") as f:
        ensure_agent_owned(f.fileno())
        yaml.safe_dump(yaml_data, f, default_flow_style=False, sort_keys=False)


def reload_profile_configs(profile_models: list[tuple[str, dict]]):
    _rebuild_profile_model_proxy_keys(profile_models)
    for profile, model in profile_models:
        if model is None:
            _reload_hermes_yaml(profile=profile)
            continue

        provider = model["provider"]
        model_id = model["model_id"]
        auth_method = model.get("auth_method", "token")
        key_obj = model["key"]
        if auth_method == "oauth_codex":
            virtual_key_name = f"vk-{provider}"
            _reload_model_oauth_codex(key_obj)
        else:
            virtual_key_name = f"vk-profile-{profile}"

        _reload_hermes_yaml(model_id, virtual_key_name, provider=provider, profile=profile)


def _read_hermes_env(profile: str) -> list[str]:
    try:
        with open(_get_hermes_path(profile, ".env"), "r") as f:
            return f.readlines()
    except FileNotFoundError:
        return []


def write_hermes_env(profile, new_env, remove_keys):
    lines = list(filter(
        lambda line: line.partition("=")[0].strip().lstrip("# ") not in remove_keys,
        _read_hermes_env(profile),
    ))
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.extend(f"{name}={value}\n" for name, value in new_env.items())

    with open(_get_hermes_path(profile, ".env"), "w") as f:
        ensure_agent_owned(f.fileno())
        f.writelines(lines)


def get_configured_providers(profile, envkey2provider):
    connectors = {}
    for line in _read_hermes_env(profile):
        name, separator, value = line.partition("=")
        provider = envkey2provider.get(name.strip())
        if not separator or provider is None:
            continue
        value = value.strip().strip("\"'")
        if value:
            connectors[provider] = {
                "provider": provider,
                "redacted_key": f"{value[:4]}…{value[-4:]}" if len(value) > 8 else value,
            }
    return list(connectors.values())


def get_configured_connectors(profile: str = "default") -> list[dict]:
    return get_configured_providers(profile, {
        "DISCORD_BOT_TOKEN": "Discord",
        "NAONAO_BOT_TOKEN": "NaoNao",
        "TELEGRAM_BOT_TOKEN": "Telegram",
        "SLACK_BOT_TOKEN": "Slack",
        "FEISHU_APP_ID": "Feishu",
        "LINE_CHANNEL_ACCESS_TOKEN": "Line",
        "WEIXIN_TOKEN": "Weixin",
        "PHOTON_PROJECT_ID": "Photon",
        "BUZZ_PRIVATE_KEY": "Buzz",
    })


def update_connector_IMs(profile: str, rows: list[dict]):
    """Replace the profile's IM connectors and write their .env keys."""
    # Configured IMs missing from rows are only removed; key=None marks them.
    old_rows = [{"provider": c["provider"], "key": None} for c in get_configured_connectors(profile)]
    # Connector access is platform-scoped; the profile-wide gate stays closed.
    env = {"GATEWAY_ALLOW_ALL_USERS": "false"}
    remove_keys = {"GATEWAY_ALLOW_ALL_USERS"}
    for row in old_rows + rows:
        key = row["key"] or {}
        if row["provider"] == "Discord":
            provider_env = {
                "DISCORD_ALLOW_ALL_USERS": key.get("allow_all_users", "true"),
                "DISCORD_BOT_TOKEN": key.get("bot_token", ""),
                "DISCORD_ALLOWED_USERS": key.get("allowed_users", ""),
                "DISCORD_HOME_CHANNEL": key.get("home_channel", ""),
                "DISCORD_HOME_CHANNEL_NAME": key.get("home_channel_name", "") or "Home",
                "DISCORD_ALLOWED_CHANNELS": key.get("allowed_channels", ""),
                "DISCORD_ALLOWED_ROLES": key.get("allowed_roles", ""),
            }
        elif row["provider"] == "NaoNao":
            provider_env = {
                "NAONAO_BOT_TOKEN": key.get("bot_token", ""),
                "NAONAO_API_BASE": "https://www.naonaoai.com",
                "NAONAO_ALLOW_ALL_USERS": key.get("allow_all_users", "true"),
                "NAONAO_ALLOWED_USERS": key.get("allowed_users", ""),
            }
        elif row["provider"] == "Telegram":
            allowed_users = key.get("allowed_users", "")
            provider_env = {
                "TELEGRAM_ALLOW_ALL_USERS": key.get("allow_all_users", "true"),
                "TELEGRAM_BOT_TOKEN": key.get("bot_token", ""),
                "TELEGRAM_ALLOWED_USERS": allowed_users,
                "TELEGRAM_HOME_CHANNEL": key.get("home_channel", "") or allowed_users,
                "TELEGRAM_HOME_CHANNEL_NAME": key.get("home_channel_name", "") or "Home",
            }
        elif row["provider"] == "Slack":
            provider_env = {
                "SLACK_ALLOW_ALL_USERS": key.get("allow_all_users", "true"),
                "SLACK_BOT_TOKEN": key.get("bot_token", ""),
                "SLACK_APP_TOKEN": key.get("app_token", ""),
                "SLACK_ALLOWED_USERS": key.get("allowed_users", ""),
                "SLACK_HOME_CHANNEL": key.get("home_channel", ""),
                "SLACK_HOME_CHANNEL_NAME": key.get("home_channel_name", "") or "Home",
            }
        elif row["provider"] == "Feishu":
            provider_env = {
                "FEISHU_ALLOW_ALL_USERS": key.get("allow_all_users", "true"),
                "FEISHU_CONNECTION_MODE": "websocket",
                "FEISHU_APP_ID": key.get("app_id", ""),
                "FEISHU_APP_SECRET": key.get("app_secret", ""),
                "FEISHU_DOMAIN": key.get("domain", "feishu"),
                "FEISHU_ALLOWED_USERS": key.get("allowed_users", ""),
                "FEISHU_HOME_CHANNEL": key.get("home_channel", ""),
            }
        elif row["provider"] == "Line":
            provider_env = {
                "LINE_ALLOW_ALL_USERS": key.get("allow_all_users", "true"),
                "LINE_CHANNEL_ACCESS_TOKEN": key.get("channel_access_token", ""),
                "LINE_CHANNEL_SECRET": key.get("channel_secret", ""),
                "LINE_ALLOWED_USERS": key.get("allowed_users", ""),
                "LINE_PUBLIC_URL": key.get("public_url", ""),
                "LINE_HOME_CHANNEL": key.get("home_channel", ""),
            }
        elif row["provider"] == "Photon":
            provider_env = {
                "PHOTON_ALLOW_ALL_USERS": key.get("allow_all_users", "true"),
                "PHOTON_PROJECT_ID": key.get("project_id", ""),
                "PHOTON_PROJECT_SECRET": key.get("project_secret", ""),
                "PHOTON_ALLOWED_USERS": key.get("allowed_users", ""),
                "PHOTON_HOME_CHANNEL": key.get("home_channel", ""),
                "PHOTON_HOME_CHANNEL_NAME": key.get("home_channel_name", "") or "Home",
            }
        elif row["provider"] == "Weixin":
            provider_env = {
                "WEIXIN_ACCOUNT_ID": key.get("account_id", ""),
                "WEIXIN_TOKEN": key.get("token", ""),
                "WEIXIN_BASE_URL": key.get("base_url", ""),
                "WEIXIN_CDN_BASE_URL": key.get("cdn_base_url", ""),
                "WEIXIN_DM_POLICY": key.get("dm_policy", "open"),
                "WEIXIN_ALLOW_ALL_USERS": key.get("allow_all_users", "true"),
                "WEIXIN_ALLOWED_USERS": key.get("allowed_users", ""),
                "WEIXIN_GROUP_POLICY": key.get("group_policy", ""),
                "WEIXIN_GROUP_ALLOWED_USERS": key.get("group_allowed_users", ""),
                "WEIXIN_HOME_CHANNEL": key.get("home_channel", ""),
            }
        elif row["provider"] == "Buzz":
            # Empty BUZZ_CHANNELS watches every channel the identity joined;
            # empty BUZZ_HOME_CHANNEL defaults to the first explicit BUZZ_CHANNELS entry.
            provider_env = {
                "BUZZ_RELAY_URL": key.get("relay_url", ""),
                "BUZZ_PRIVATE_KEY": key.get("private_key", ""),
                "BUZZ_CHANNELS": key.get("watched_channels", ""),
                "BUZZ_HOME_CHANNEL": key.get("home_channel", ""),
                "BUZZ_ALLOWED_USERS": key.get("allowed_users", ""),
                "BUZZ_ALLOW_ALL_USERS": key.get("allow_all_users", "false"),
            }
        else:
            raise NotImplementedError(f"provider '{row['provider']}' not implemented yet.")
        remove_keys.update(provider_env)
        if row["key"] is not None:
            env.update(provider_env)
    write_hermes_env(profile, env, remove_keys)
    if any(row["provider"] == "Buzz" for row in rows):
        publish_buzz_profile(profile, get_hermes_agent_name(profile))


def get_configured_passwords(profile: str = "default") -> list[dict]:
    return get_configured_providers(profile, {
        "OP_SERVICE_ACCOUNT_TOKEN": "OnePassword",
        "BW_SESSION": "Bitwarden",
    })


def update_password_managers(profile: str, rows: list[dict]):
    """Log in to the selected password managers and write the profile's .env keys."""
    env = {}
    for row in rows:
        key = row.get("key") or {}
        if row["provider"] == "OnePassword":
            env["OP_SERVICE_ACCOUNT_TOKEN"] = str(key.get("service_account_token") or "")
        elif row["provider"] == "Bitwarden":
            # Container path of the profile's bw state, on the persistent hermes volume.
            home = "/home/agent/.hermes"
            if profile != "default":
                home += f"/profiles/{profile}"
            env["BITWARDENCLI_APPDATA_DIR"] = f"{home}/bitwarden"
            env["BW_SESSION"] = bitwarden_session(env["BITWARDENCLI_APPDATA_DIR"], key)
        else:
            raise NotImplementedError(f"provider '{row['provider']}' not implemented yet.")
    # Remove every password-manager key first, so unbinding Bitwarden also drops its stale BW_SESSION.
    write_hermes_env(profile, env, (
        "OP_SERVICE_ACCOUNT_TOKEN",
        "BW_SESSION",
        "BITWARDENCLI_APPDATA_DIR",
    ))


# Timezone is shared by every agent in the sandbox.
def get_hermes_timezone() -> dict:
    with open(_get_hermes_path("default", "config.yaml"), "r") as f:
        yaml_data = yaml.safe_load(f) or {}

    timezone_str = yaml_data.get("timezone") or ""
    return {"timezone": timezone_str}


def update_hermes_timezone(timezone_str: str):
    for profile in (agent["id"] for agent in get_hermes_agents()):
        path = _get_hermes_path(profile, "config.yaml")
        with open(path, "r") as f:
            yaml_data = yaml.safe_load(f) or {}

        if timezone_str:
            yaml_data["timezone"] = timezone_str
        elif "timezone" in yaml_data:
            del yaml_data["timezone"]

        with open(path, "w") as f:
            ensure_agent_owned(f.fileno())
            yaml.safe_dump(yaml_data, f, default_flow_style=False, sort_keys=False)

    with open(BROWSER_TIMEZONE_CONFIG_FILE, "w", encoding="utf-8") as f:
        f.write(f"{timezone_str}\n")
