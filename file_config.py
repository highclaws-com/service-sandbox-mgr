import ipaddress
import json
import os
import re
import shutil
import urllib.request
import yaml
import tomlkit
from fastapi import HTTPException

HOST_SECRETS_DIR = os.environ.get("HOST_SECRETS_DIR", "/host_secrets")
CLAWSHELL_CONFIG_PATH = "/host_config/clawshell.toml"
HERMES_DIR = "/host_config/hermes"
MODEL_PROXY_STATS_FILE = os.environ.get("MODEL_PROXY_STATS_FILE", "/mnt/clawshell/stats.json")
MODEL_PROXY_HISTORY_FILE = os.environ.get("MODEL_PROXY_HISTORY_FILE", "/mnt/clawshell/history.json")
# Records whether the provision callback has ever completed successfully.
PROVISION_CALLBACK_MARKER = os.environ.get(
    "PROVISION_CALLBACK_MARKER",
    "/mnt/jfs/supervisor/provision_callback_completed",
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
PROFILE_NAME_REGEX = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
SANDBOX_HERMES_DIR = "/home/agent/.hermes"
NAMED_PROFILE_INFRA_DIRS = (
    (f"{SANDBOX_HERMES_DIR}/hooks/notification", "hooks/notification"),
    (f"{SANDBOX_HERMES_DIR}/plugins/cron_capture", "plugins/cron_capture"),
)
SHARED_API_SERVER_ENV_KEYS = ("API_SERVER_KEY", "API_SERVER_ENABLED")
ENV_ASSIGNMENT_REGEX = re.compile(
    r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$"
)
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


def _get_hermes_path(profile: str, filename: str) -> str:
    assert filename in {"config.yaml", ".env", "SOUL.md", "profile.yaml"}, filename
    if not PROFILE_NAME_REGEX.fullmatch(profile):
        raise ValueError("Invalid agent name")
    if profile != "default":
        return os.path.join(HERMES_PROFILES_DIR, profile, filename)
    return os.path.join(HERMES_DIR, filename)


def _get_hermes_agent_name(profile: str) -> str | None:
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
    for profile in sorted(os.listdir(HERMES_PROFILES_DIR)):
        profile_dir = os.path.join(HERMES_PROFILES_DIR, profile)
        profile_meta = os.path.join(profile_dir, "profile.yaml")
        if os.path.isdir(profile_dir) and os.path.isfile(profile_meta):
            profiles.append(profile)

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


def set_hermes_agent(profile: str, display_name: str | None, model_rid: int | None):
    with open(_get_hermes_path(profile, "profile.yaml"), "w", encoding="utf-8") as f:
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
            f.write(content)


def copy_default_config_to_profile(profile: str):
    shutil.copyfile(
        _get_hermes_path("default", "config.yaml"),
        _get_hermes_path(profile, "config.yaml"),
    )


def _merge_shared_api_server_env(default_env: str, profile_env: str):
    if not os.path.isfile(default_env):
        return

    shared_values = {}
    with open(default_env, "r", encoding="utf-8") as f:
        for line in f:
            match = ENV_ASSIGNMENT_REGEX.match(line.rstrip("\r\n"))
            if match and match.group(1) in SHARED_API_SERVER_ENV_KEYS:
                shared_values[match.group(1)] = match.group(2)

    if not shared_values:
        return

    try:
        with open(profile_env, "r", encoding="utf-8") as f:
            profile_lines = f.readlines()
    except FileNotFoundError:
        profile_lines = []

    merged_lines = []
    replaced = set()
    for line in profile_lines:
        match = ENV_ASSIGNMENT_REGEX.match(line.rstrip("\r\n"))
        key = match.group(1) if match else None
        if key not in shared_values:
            merged_lines.append(line)
            continue
        if key not in replaced:
            newline = "\r\n" if line.endswith("\r\n") else "\n"
            merged_lines.append(f"{key}={shared_values[key]}{newline}")
            replaced.add(key)

    missing = [
        key for key in SHARED_API_SERVER_ENV_KEYS
        if key in shared_values and key not in replaced
    ]
    if missing and merged_lines and not merged_lines[-1].endswith(("\n", "\r")):
        merged_lines[-1] += "\n"
    merged_lines.extend(f"{key}={shared_values[key]}\n" for key in missing)

    with open(profile_env, "w", encoding="utf-8") as f:
        f.writelines(merged_lines)


def provision_named_profile_infrastructure(profile: str, sandbox_exec):
    """Populate multiplex-only profile assets without replacing profile state."""
    if profile == "default":
        return

    profile_dir = os.path.join(HERMES_PROFILES_DIR, profile)
    # Validate the profile name before constructing either host or container paths.
    profile_env = _get_hermes_path(profile, ".env")
    default_env = _get_hermes_path("default", ".env")
    os.makedirs(profile_dir, exist_ok=True)
    _merge_shared_api_server_env(default_env, profile_env)

    sandbox_profile_dir = f"{SANDBOX_HERMES_DIR}/profiles/{profile}"
    for source, relative_target in NAMED_PROFILE_INFRA_DIRS:
        target = f"{sandbox_profile_dir}/{relative_target}"
        # hooks/plugins are image assets and are not mounted into sandbox_mgr.
        # Copy only missing files so repeated agent updates preserve profile state.
        sandbox_exec(
            "sh", "-c",
            'if [ -d "$1" ]; then mkdir -p "$2" && cp -a -n "$1"/. "$2"/; fi',
            "provision-profile-infrastructure", source, target,
        )


def provision_callback_completed(completed=False):
    if completed:
        with open(PROVISION_CALLBACK_MARKER, "a"):
            pass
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
    if display_name := _get_hermes_agent_name(profile):
        prompt = f"{HERMES_PERSONA_NAME_PREFIX}{display_name}\n\n{prompt}"

    with open(_get_hermes_path(profile, "SOUL.md"), "w", encoding="utf-8") as f:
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
    _set_model_context_len(yaml_data, provider, model_id)

    with open(path, "w") as f:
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


def reload_hermes_env(
    provider: str,
    auth_method: str = "token",
    key: dict = {},
    prefix: str = "",
    profile: str = "default",
):
    env_path = _get_hermes_path(profile, ".env")
    try:
        with open(env_path, "r") as f:
            lines = f.readlines()
    except FileNotFoundError:
        lines = []

    if provider == "Discord":
        env = {
            "DISCORD_BOT_TOKEN": key.get("bot_token", ""),
            "DISCORD_ALLOWED_USERS": key.get("allowed_users", ""),
            "DISCORD_HOME_CHANNEL": key.get("home_channel", ""),
            "DISCORD_HOME_CHANNEL_NAME": key.get("home_channel_name", "") or "Home",
        }
    elif provider == "Telegram":
        allowed_users = key.get("allowed_users", "")
        env = {
            "TELEGRAM_BOT_TOKEN": key.get("bot_token", ""),
            "TELEGRAM_ALLOWED_USERS": allowed_users,
            "TELEGRAM_HOME_CHANNEL": key.get("home_channel", "") or allowed_users,
            "TELEGRAM_HOME_CHANNEL_NAME": key.get("home_channel_name", "") or "Home",
        }
    elif provider == "Slack":
        env = {
            "SLACK_BOT_TOKEN": key.get("bot_token", ""),
            "SLACK_APP_TOKEN": key.get("app_token", ""),
            "SLACK_ALLOWED_USERS": key.get("allowed_users", ""),
            "SLACK_HOME_CHANNEL": key.get("home_channel", ""),
            "SLACK_HOME_CHANNEL_NAME": key.get("home_channel_name", "") or "Home",
        }
    elif provider == "Feishu":
        env = {
            "FEISHU_CONNECTION_MODE": "websocket",
            "FEISHU_APP_ID": key.get("app_id", ""),
            "FEISHU_APP_SECRET": key.get("app_secret", ""),
            "FEISHU_DOMAIN": key.get("domain", "feishu"),
            "FEISHU_ALLOWED_USERS": key.get("allowed_users", ""),
            "FEISHU_HOME_CHANNEL": key.get("home_channel", ""),
        }
    elif provider == "Line":
        env = {
            "LINE_CHANNEL_ACCESS_TOKEN": key.get("channel_access_token", ""),
            "LINE_CHANNEL_SECRET": key.get("channel_secret", ""),
            "LINE_ALLOWED_USERS": key.get("allowed_users", ""),
            "LINE_PUBLIC_URL": key.get("public_url", ""),
            "LINE_HOME_CHANNEL": key.get("home_channel", ""),
        }
    elif provider == "Weixin":
        env = {
            "WEIXIN_ACCOUNT_ID": key.get("account_id", ""),
            "WEIXIN_TOKEN": key.get("token", ""),
            "WEIXIN_BASE_URL": key.get("base_url", ""),
            "WEIXIN_CDN_BASE_URL": key.get("cdn_base_url", ""),
            "WEIXIN_DM_POLICY": key.get("dm_policy", ""),
            "WEIXIN_ALLOW_ALL_USERS": key.get("allow_all_users", ""),
            "WEIXIN_ALLOWED_USERS": key.get("allowed_users", ""),
            "WEIXIN_GROUP_POLICY": key.get("group_policy", ""),
            "WEIXIN_GROUP_ALLOWED_USERS": key.get("group_allowed_users", ""),
            "WEIXIN_HOME_CHANNEL": key.get("home_channel", ""),
        }
    else:
        raise NotImplementedError(f"provider '{provider}' not implemented yet.")

    # Profiles have separate .env files; allow bound IM users directly so
    # Hermes never enters its pairing flow for connector messages.
    env["GATEWAY_ALLOW_ALL_USERS"] = "true"

    env_keys = set(env.keys())
    filtered_lines = []
    for line in lines:
        should_remove = False
        for env_key in env_keys:
            if f"{env_key}=" in line:
                should_remove = True
                break
        if not should_remove:
            filtered_lines.append(line)
    lines = filtered_lines
    lines.extend(f"{prefix}{env_key}={value}\n" for env_key, value in env.items())

    with open(env_path, "w") as f:
        f.writelines(lines)


def get_configured_connector_providers(profile: str = "default") -> list:
    providers = []
    try:
        with open(_get_hermes_path(profile, ".env"), "r") as f:
            lines = f.readlines()
        for line in lines:
            if line.startswith("DISCORD_"):
                providers.append("Discord")
            elif line.startswith("TELEGRAM_"):
                providers.append("Telegram")
            elif line.startswith("SLACK_"):
                providers.append("Slack")
            elif line.startswith("FEISHU_"):
                providers.append("Feishu")
            elif line.startswith("LINE_"):
                providers.append("Line")
            elif line.startswith("WEIXIN_"):
                providers.append("Weixin")
    except Exception:
        pass
    return list(set(providers))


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
            yaml.safe_dump(yaml_data, f, default_flow_style=False, sort_keys=False)

    with open(BROWSER_TIMEZONE_CONFIG_FILE, "w", encoding="utf-8") as f:
        f.write(f"{timezone_str}\n")
