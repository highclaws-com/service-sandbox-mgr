import file_config


def test_provision_named_profile_merges_api_server_env_idempotently(tmp_path, monkeypatch):
    hermes_dir = tmp_path / "hermes"
    profile_dir = hermes_dir / "profiles" / "worker"
    profile_dir.mkdir(parents=True)
    (hermes_dir / ".env").write_text(
        "API_SERVER_KEY=shared-key\n"
        "API_SERVER_ENABLED=true\n"
        "TELEGRAM_BOT_TOKEN=default-token\n",
        encoding="utf-8",
    )
    profile_env = profile_dir / ".env"
    profile_env.write_text(
        "# Created by hermes profile create\n"
        "TELEGRAM_BOT_TOKEN=profile-token\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(file_config, "HERMES_DIR", str(hermes_dir))
    monkeypatch.setattr(file_config, "HERMES_PROFILES_DIR", str(hermes_dir / "profiles"))
    sandbox_calls = []
    sandbox_exec = lambda *args: sandbox_calls.append(args)

    file_config.provision_named_profile_infrastructure("worker", sandbox_exec)
    first_result = profile_env.read_text(encoding="utf-8")
    file_config.provision_named_profile_infrastructure("worker", sandbox_exec)

    assert first_result == (
        "# Created by hermes profile create\n"
        "TELEGRAM_BOT_TOKEN=profile-token\n"
        "API_SERVER_KEY=shared-key\n"
        "API_SERVER_ENABLED=true\n"
    )
    assert profile_env.read_text(encoding="utf-8") == first_result
    assert "default-token" not in first_result
