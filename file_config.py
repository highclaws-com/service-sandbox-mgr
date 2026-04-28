import json
import yaml
import tomlkit
from fastapi import HTTPException


def reload_model_oauth_codex(key_obj: dict):
    codex_path = "/host_app/sandbox_model_proxy/codex.json"
    with open(codex_path, "w") as f:
        json.dump(key_obj, f, indent=2)


def reload_model_token(virtual_key_name: str, actual_key: str):
    clawshell_path = "/host_app/sandbox_model_proxy/clawshell.toml"
    with open(clawshell_path, "r") as f:
        toml_data = tomlkit.load(f)

    # Look for the matching virtual_key in keys array
    for key_cfg in toml_data.get("keys", []):
        if key_cfg.get("virtual_key") == virtual_key_name:
            key_cfg["real_key"] = actual_key
            break

    with open(clawshell_path, "w") as f:
        tomlkit.dump(toml_data, f)


def reload_hermes_yaml(model_id: str = "unset", virtual_key_name: str = "unset"):
    hermes_path = "/host_app/sandbox_env_default/hermes/config.yaml"
    with open(hermes_path, "r") as f:
        yaml_data = yaml.safe_load(f)

    yaml_data["model"]["default"] = model_id
    yaml_data["model"]["api_key"] = virtual_key_name

    with open(hermes_path, "w") as f:
        yaml.safe_dump(yaml_data, f, default_flow_style=False, sort_keys=False)


def reload_hermes_env(provider: str, token: str = "", channel: str = "", prefix: str = ""):
    env_path = "/host_app/sandbox_env_default/hermes/env"
    with open(env_path, "r") as f:
        lines = f.readlines()

    if provider == "discord":
        for i, line in enumerate(lines):
            if "DISCORD_BOT_TOKEN=" in line:
                lines[i] = f"{prefix}DISCORD_BOT_TOKEN={token}\n"
            elif "DISCORD_HOME_CHANNEL=" in line:
                lines[i] = f"{prefix}DISCORD_HOME_CHANNEL={channel}\n"
    else:
        raise NotImplementedError(f"provider '{provider}' not implemented yet.")

    with open(env_path, "w") as f:
        f.writelines(lines)


def get_configured_model_providers() -> list:
    hermes_path = "/host_app/sandbox_env_default/hermes/config.yaml"
    try:
        with open(hermes_path, "r") as f:
            yaml_data = yaml.safe_load(f)
        api_key = yaml_data.get("model", {}).get("api_key", "")
        if api_key.startswith("vk-"):
            return [api_key[3:]] # extract provider string from key format convention!
    except Exception:
        pass
    return []


def get_configured_connector_providers() -> list:
    env_path = "/host_app/sandbox_env_default/hermes/env"
    providers = []
    try:
        with open(env_path, "r") as f:
            lines = f.readlines()
        for line in lines:
            if line.startswith("DISCORD_BOT_TOKEN="):
                providers.append("discord")
                break
    except Exception:
        pass
    return providers
