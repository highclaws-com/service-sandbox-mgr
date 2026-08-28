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
HOST_MODEL_PROXY_DIR = os.environ.get("HOST_MODEL_PROXY_DIR", "/host_app/sandbox_model_proxy")
HOST_ENV_DEFAULT_DIR = os.environ.get("HOST_ENV_DEFAULT_DIR", "/host_app/sandbox_env_default")
MODEL_PROXY_STATS_FILE = os.environ.get("MODEL_PROXY_STATS_FILE", "/mnt/clawshell/stats.json")
MODEL_PROXY_HISTORY_FILE = os.environ.get("MODEL_PROXY_HISTORY_FILE", "/mnt/clawshell/history.json")
MODEL_BOOTSTRAP_MARKER = os.environ.get(
    "MODEL_BOOTSTRAP_MARKER", "/mnt/clawshell/model_bootstrap_completed"
)
BROWSER_EGRESS_CONFIG_FILE = os.environ.get(
    "BROWSER_EGRESS_CONFIG_FILE", "/mnt/browser_egress/wg_ip"
)
BROWSER_TIMEZONE_CONFIG_FILE = os.environ.get(
    "BROWSER_TIMEZONE_CONFIG_FILE", "/mnt/browser_egress/timezone"
)
MODEL_PROXY_HISTORY_SCHEMA = {
    "last_model": "",
    "history": {},
    "last_stats": {
        "input_tokens": 0,
        "output_tokens": 0,
    },
}
CODEX_PATH = os.path.join(HOST_SECRETS_DIR, "codex.json")
CLAWSHELL_CONFIG_PATH = os.path.join(HOST_MODEL_PROXY_DIR, "clawshell.toml")
HERMES_DIR = os.path.join(HOST_ENV_DEFAULT_DIR, "hermes")
HERMES_PROFILES_DIR = os.path.join(HERMES_DIR, "profiles")
PROFILE_NAME_REGEX = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MAX_PERSONA_PROMPT_WORDS = 800
WORD_REGEX = re.compile(
    r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uac00-\ud7af]|[A-Za-z0-9_]+(?:[-'][A-Za-z0-9_]+)*"
)
HERMES_PERSONA_PROMPT_SUFFIX = """
**Important**:
* Hermes is the underlying runtime/tooling platform, not your persona or identity.
* Your name is defined by the prompt above (if any). Users may rename you as they wish.
""".strip()


def _get_hermes_path(profile: str, filename: str) -> str:
    assert filename in {"config.yaml", ".env", "SOUL.md", "profile.yaml"}, filename
    if not PROFILE_NAME_REGEX.fullmatch(profile):
        raise ValueError("Invalid agent name")
    if profile != "default":
        return os.path.join(HERMES_PROFILES_DIR, profile, filename)
    return os.path.join(HERMES_DIR, "env" if filename == ".env" else filename)


def get_hermes_profile_display_names() -> dict:
    profiles = {"default": None}
    for profile in sorted(os.listdir(HERMES_PROFILES_DIR)):
        profile_dir = os.path.join(HERMES_PROFILES_DIR, profile)
        if not os.path.isdir(profile_dir):
            continue
        with open(_get_hermes_path(profile, "profile.yaml"), "r") as f:
            meta = yaml.safe_load(f) or {}
        profiles[profile] = meta.get("display_name")
    return profiles


def clone_hermes_profile_defaults(profile: str, display_name: str):
    shutil.copyfile(
        _get_hermes_path("default", "config.yaml"),
        _get_hermes_path(profile, "config.yaml"),
    )
    with open(_get_hermes_path(profile, "profile.yaml"), "w", encoding="utf-8") as f:
        yaml.safe_dump({"display_name": display_name}, f, sort_keys=False)


def _model_bootstrap_completed(completed=False):
    if completed:
        with open(MODEL_BOOTSTRAP_MARKER, "a"):
            pass
    return os.path.exists(MODEL_BOOTSTRAP_MARKER)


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
    with open(_get_hermes_path(profile, "SOUL.md"), "w", encoding="utf-8") as f:
        f.write(prompt)
        if not prompt.endswith("\n"):
            f.write("\n")

    return {
        "word_count": word_count,
        "word_limit": MAX_PERSONA_PROMPT_WORDS,
    }


def _reload_model_oauth_codex(key_obj: dict):
    with open(CODEX_PATH, "w") as f:
        json.dump(key_obj, f, indent=2)


def _reload_model_proxy_keymap(virtual_key_name: str, actual_key: str):
    with open(CLAWSHELL_CONFIG_PATH, "r") as f:
        toml_data = tomlkit.load(f)

    # Look for the matching virtual_key in keys array
    for key_cfg in toml_data.get("keys", []):
        if key_cfg.get("virtual_key") == virtual_key_name:
            key_cfg["real_key"] = actual_key
            break

    with open(CLAWSHELL_CONFIG_PATH, "w") as f:
        tomlkit.dump(toml_data, f)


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
    model_history = MODEL_PROXY_HISTORY_SCHEMA
    if os.path.exists(MODEL_PROXY_HISTORY_FILE):
        try:
            with open(MODEL_PROXY_HISTORY_FILE, "r") as f:
                model_history = json.load(f)
        except (OSError, ValueError):
            print(f"[WARNING] model history file unreadable, reset to default")
            model_history = MODEL_PROXY_HISTORY_SCHEMA

    # Per-model token counters for UI display only. Attribute the live
    # counter delta (since the last model was installed) to the model.
    last_model = model_history["last_model"]
    history = model_history["history"]
    if last_model:
        last_model_history = history.get(last_model, {})
        history[last_model] = {
            "input_tokens": last_model_history.get("input_tokens", 0) + max(0,
                stats["prompt_tokens_total"]
                - model_history["last_stats"]["input_tokens"]
            ),
            "output_tokens": last_model_history.get("output_tokens", 0) + max(0,
                stats["completion_tokens_total"]
                - model_history["last_stats"]["output_tokens"]
            ),
        }

    return {
        **stats,
        "total_tokens_used": (
            stats["prompt_tokens_total"] + stats["completion_tokens_total"]
        ),
        "history": history,
    }


def set_model_proxy_history(switch_model):
    # Reset per-model state for the new model.
    model_history = {
        "last_model": switch_model,
        "history": get_model_proxy_history()["history"],
        "last_stats": {
            "input_tokens": 0,
            "output_tokens": 0,
        },
    }
    with open(MODEL_PROXY_HISTORY_FILE, "w") as f:
        json.dump(model_history, f, indent=2)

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
    model_id = model_id.split(":", 1)[0].rsplit("/", 1)[-1]
    return registry.get(provider, {}).get(model_id)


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
    yaml_data["model"] = model_cfg
    _set_model_context_len(yaml_data, provider, model_id)

    with open(path, "w") as f:
        yaml.safe_dump(yaml_data, f, default_flow_style=False, sort_keys=False)


def reload_profile_configs(profile_models: list[tuple[str, dict]]):
    # Calling without model arguments resets the profile's model to unset.
    for profile in get_hermes_profile_display_names():
        _reload_hermes_yaml(profile=profile)

    for profile, model in profile_models:
        provider = model["provider"]
        model_id = model["model_id"]
        auth_method = model.get("auth_method", "token")
        key_obj = model["key"]
        virtual_key_name = f"vk-{provider}"
        if auth_method == "oauth_codex":
            _reload_model_oauth_codex(key_obj)
        else:
            _reload_model_proxy_keymap(virtual_key_name, key_obj["key"])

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


def get_configured_models(profile: str = "default") -> list:
    try:
        with open(_get_hermes_path(profile, "config.yaml"), "r") as f:
            yaml_data = yaml.safe_load(f)
        model_cfg = yaml_data.get("model", {})
        api_key = model_cfg.get("api_key", "")
        model_id = model_cfg.get("default", "unset")
        model_name = model_id.split("/")[-1]
        context_length = model_cfg.get("context_length")
        if api_key.startswith("vk-"):
            provider = api_key[3:] # extract provider string from key format convention!
            return [{"provider": provider, "model_name": model_name, "context_length": context_length}]
    except Exception:
        pass
    return []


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
    for profile in get_hermes_profile_display_names():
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
