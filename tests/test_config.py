from pathlib import Path

from h2sync.config import Config


def test_empty_variables_mean_unset(monkeypatch) -> None:
    for name in (
        "PASSWORD_FILE",
        "NTFY_SERVER",
        "NTFY_TOPIC_FILE",
        "NTFY_TOKEN_FILE",
        "GOTIFY_URL",
        "GOTIFY_TOKEN_FILE",
        "PUBLIC_URL",
        "DEVICES_DIR",
    ):
        monkeypatch.setenv(f"H2SYNC_{name}", "")
    config = Config()
    assert config.password_file is None and config.password() is None
    assert config.gotify_url is None and config.gotify_token() is None
    assert config.ntfy_topic() is None and config.ntfy_token() is None
    assert config.ntfy_server_url == "https://ntfy.sh"
    assert config.devices_dir is None and config.public_url is None


def test_values_from_the_environment(tmp_path: Path, monkeypatch) -> None:
    secret = tmp_path / "password"
    secret.write_text("hunter2\n")
    monkeypatch.setenv("H2SYNC_PASSWORD_FILE", str(secret))
    monkeypatch.setenv("H2SYNC_DEVICES_DIR", "/devices")
    monkeypatch.setenv("H2SYNC_ALLOWED_ORIGINS", '["https://h2sync.example.ts.net"]')
    config = Config()
    assert config.password() == "hunter2"
    assert config.devices_dir == Path("/devices")
    assert config.allowed_origins == ["https://h2sync.example.ts.net"]
