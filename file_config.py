import json
import os
import re
import yaml
import tomlkit
from fastapi import HTTPException

HOST_SECRETS_DIR = os.environ.get("HOST_SECRETS_DIR", "/host_secrets")
HOST_MODEL_PROXY_DIR = os.environ.get("HOST_MODEL_PROXY_DIR", "/host_app/sandbox_model_proxy")
HOST_ENV_DEFAULT_DIR = os.environ.get("HOST_ENV_DEFAULT_DIR", "/host_app/sandbox_env_default")
MODEL_PROXY_STATS_FILE = os.environ.get("MODEL_PROXY_STATS_FILE", "/mnt/clawshell/stats.json")

CODEX_PATH = os.path.join(HOST_SECRETS_DIR, "codex.json")
CLAWSHELL_CONFIG_PATH = os.path.join(HOST_MODEL_PROXY_DIR, "clawshell.toml")
HERMES_CONFIG_PATH = os.path.join(HOST_ENV_DEFAULT_DIR, "hermes/config.yaml")
HERMES_ENV_PATH = os.path.join(HOST_ENV_DEFAULT_DIR, "hermes/env")
HERMES_SOUL_PATH = os.path.join(HOST_ENV_DEFAULT_DIR, "hermes/SOUL.md")
MAX_PERSONA_PROMPT_WORDS = 800
WORD_REGEX = re.compile(
    r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uac00-\ud7af]|[A-Za-z0-9_]+(?:[-'][A-Za-z0-9_]+)*"
)
HERMES_PERSONA_PROMPT_SUFFIX = """
**Important**:
* Hermes is the underlying runtime/tooling platform, not your persona or identity.
* Your name is defined by the prompt above (if any). Users may rename you as they wish.
""".strip()


def count_persona_prompt_words(prompt: str) -> int:
    return len(WORD_REGEX.findall(prompt))


def get_hermes_persona_prompt() -> dict:
    with open(HERMES_SOUL_PATH, "r", encoding="utf-8") as f:
        prompt = f.read()

    prompt = prompt.strip()
    if prompt.endswith(HERMES_PERSONA_PROMPT_SUFFIX):
        prompt = prompt[:-len(HERMES_PERSONA_PROMPT_SUFFIX)].strip()

    return {
        "prompt": prompt,
        "word_count": count_persona_prompt_words(prompt),
        "word_limit": MAX_PERSONA_PROMPT_WORDS,
    }


def update_hermes_persona_prompt(prompt: str) -> dict:
    prompt = prompt.strip()
    if not prompt:
        raise ValueError("Persona prompt cannot be empty")

    word_count = count_persona_prompt_words(prompt)
    if word_count > MAX_PERSONA_PROMPT_WORDS:
        raise ValueError("Persona prompt exceeds word limit")

    prompt = f"{prompt}\n\n{HERMES_PERSONA_PROMPT_SUFFIX}"
    with open(HERMES_SOUL_PATH, "w", encoding="utf-8") as f:
        f.write(prompt)
        if not prompt.endswith("\n"):
            f.write("\n")

    return {
        "word_count": word_count,
        "word_limit": MAX_PERSONA_PROMPT_WORDS,
    }


def reload_model_oauth_codex(key_obj: dict):
    with open(CODEX_PATH, "w") as f:
        json.dump(key_obj, f, indent=2)


def reload_model_token(virtual_key_name: str, actual_key: str):
    with open(CLAWSHELL_CONFIG_PATH, "r") as f:
        toml_data = tomlkit.load(f)

    # Look for the matching virtual_key in keys array
    for key_cfg in toml_data.get("keys", []):
        if key_cfg.get("virtual_key") == virtual_key_name:
            key_cfg["real_key"] = actual_key
            break

    with open(CLAWSHELL_CONFIG_PATH, "w") as f:
        tomlkit.dump(toml_data, f)


def get_model_proxy_stats():
    stats = {
        "status": "ok",
        "requests_total": 0,
        "prompt_tokens_total": 0,
        "completion_tokens_total": 0,
    }
    if not os.path.exists(MODEL_PROXY_STATS_FILE):
        return stats

    with open(MODEL_PROXY_STATS_FILE, "r") as f:
        data = json.load(f)

    requests_total = int(data.get("requests_total", 0) or 0)
    prompt_tokens_total = int(data.get("prompt_tokens_total", 0) or 0)
    completion_tokens_total = int(data.get("completion_tokens_total", 0) or 0)
    stats.update({
        "requests_total": requests_total,
        "prompt_tokens_total": prompt_tokens_total,
        "completion_tokens_total": completion_tokens_total,
        "total_tokens_used": prompt_tokens_total + completion_tokens_total,
    })
    return stats


def reset_model_proxy_stats():
    empty_stats = {
        "requests_total": 0,
        "prompt_tokens_total": 0,
        "completion_tokens_total": 0,
    }
    with open(MODEL_PROXY_STATS_FILE, "w") as f:
        json.dump(empty_stats, f, indent=2)


def reload_hermes_yaml(model_id: str = "unset", virtual_key_name: str = "unset"):
    with open(HERMES_CONFIG_PATH, "r") as f:
        yaml_data = yaml.safe_load(f)

    yaml_data["model"]["default"] = model_id
    yaml_data["model"]["api_key"] = virtual_key_name

    with open(HERMES_CONFIG_PATH, "w") as f:
        yaml.safe_dump(yaml_data, f, default_flow_style=False, sort_keys=False)


def reload_hermes_env(provider: str, auth_method: str = "token", key: dict = {}, prefix: str = ""):
    with open(HERMES_ENV_PATH, "r") as f:
        lines = f.readlines()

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

    with open(HERMES_ENV_PATH, "w") as f:
        f.writelines(lines)


def get_configured_models() -> list:
    try:
        with open(HERMES_CONFIG_PATH, "r") as f:
            yaml_data = yaml.safe_load(f)
        api_key = yaml_data.get("model", {}).get("api_key", "")
        model_id = yaml_data.get("model", {}).get("default", "unset")
        model_name = model_id.split("/")[-1]
        if api_key.startswith("vk-"):
            provider = api_key[3:] # extract provider string from key format convention!
            return [{"provider": provider, "model_name": model_name}]
    except Exception:
        pass
    return []


def get_configured_connector_providers() -> list:
    providers = []
    try:
        with open(HERMES_ENV_PATH, "r") as f:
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


def get_hermes_timezone() -> dict:
    with open(HERMES_CONFIG_PATH, "r") as f:
        yaml_data = yaml.safe_load(f) or {}

    timezone_str = yaml_data.get("timezone") or ""
    return {"timezone": timezone_str}


def update_hermes_timezone(timezone_str: str):
    with open(HERMES_CONFIG_PATH, "r") as f:
        yaml_data = yaml.safe_load(f)

    if timezone_str:
        yaml_data["timezone"] = timezone_str
    elif "timezone" in yaml_data:
        del yaml_data["timezone"]

    with open(HERMES_CONFIG_PATH, "w") as f:
        yaml.safe_dump(yaml_data, f, default_flow_style=False, sort_keys=False)
