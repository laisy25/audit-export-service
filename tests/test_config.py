"""配置解析：缺项、越界、示例密钥都要在启动时失败，而不是带病运行。"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.config import ConfigError, Settings

BASE = {
    "AUDIT_DATABASE_URL": "postgresql+psycopg://postgres@127.0.0.1:5432/audit_export",
    "AUDIT_LINK_SIGNING_KEY": "unit-test-signing-key-0123456789",
}


@pytest.fixture
def env(monkeypatch):
    def apply(**overrides):
        for key in list(__import__("os").environ):
            if key.startswith("AUDIT_"):
                monkeypatch.delenv(key, raising=False)
        values = dict(BASE)
        values.update(overrides)
        for key, value in values.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, str(value))

    return apply


def test_defaults_match_acceptance_numbers(env):
    env()
    settings = Settings.from_env()
    assert settings.link_ttl == timedelta(minutes=15)
    assert settings.download_limit == 3
    assert settings.max_range_days == 31
    assert settings.page_size == 200
    assert settings.timezone == "Asia/Shanghai"
    assert settings.min_reason_chars == 10
    assert settings.worker_max_attempts == 3


def test_env_overrides_are_applied(env):
    env(
        AUDIT_LINK_TTL_MINUTES="30",
        AUDIT_DOWNLOAD_LIMIT="5",
        AUDIT_MAX_RANGE_DAYS="7",
        AUDIT_PAGE_SIZE="50",
        AUDIT_TIMEZONE="UTC",
        AUDIT_WORKER_POLL_MS="500",
    )
    settings = Settings.from_env()
    assert settings.link_ttl == timedelta(minutes=30)
    assert settings.download_limit == 5
    assert settings.max_range_days == 7
    assert settings.page_size == 50
    assert settings.timezone == "UTC"
    assert settings.worker_poll_seconds == 0.5


def test_missing_database_url_fails(env):
    env(AUDIT_DATABASE_URL=None)
    with pytest.raises(ConfigError, match="AUDIT_DATABASE_URL"):
        Settings.from_env()


def test_missing_signing_key_fails(env):
    env(AUDIT_LINK_SIGNING_KEY=None)
    with pytest.raises(ConfigError, match="AUDIT_LINK_SIGNING_KEY"):
        Settings.from_env()


def test_short_signing_key_fails(env):
    env(AUDIT_LINK_SIGNING_KEY="short")
    with pytest.raises(ConfigError, match="16"):
        Settings.from_env()


def test_placeholder_signing_key_fails(env):
    env(AUDIT_LINK_SIGNING_KEY="change-me-in-production-0000")
    with pytest.raises(ConfigError, match="示例值"):
        Settings.from_env()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("AUDIT_DOWNLOAD_LIMIT", "0"),
        ("AUDIT_LINK_TTL_MINUTES", "0"),
        ("AUDIT_MAX_RANGE_DAYS", "0"),
        ("AUDIT_PAGE_SIZE", "0"),
        ("AUDIT_WORKER_MAX_ATTEMPTS", "11"),
        ("AUDIT_CLOCK_SKEW_SECONDS", "-1"),
    ],
)
def test_out_of_range_values_fail(env, name, value):
    env(**{name: value})
    with pytest.raises(ConfigError):
        Settings.from_env()


@pytest.mark.parametrize("name", ["AUDIT_DOWNLOAD_LIMIT", "AUDIT_PAGE_SIZE", "AUDIT_WORKER_POLL_MS"])
def test_non_integer_values_fail(env, name):
    env(**{name: "three"})
    with pytest.raises(ConfigError, match="整数"):
        Settings.from_env()


def test_unknown_timezone_fails(env):
    env(AUDIT_TIMEZONE="Mars/Olympus")
    with pytest.raises(ConfigError, match="时区"):
        Settings.from_env()


def test_cors_origins_split_and_trim(env):
    env(AUDIT_CORS_ORIGINS=" https://a.example.com , https://b.example.com ,")
    settings = Settings.from_env()
    assert settings.cors_origins == ("https://a.example.com", "https://b.example.com")


def test_tz_property_returns_zoneinfo(env):
    env(AUDIT_TIMEZONE="Asia/Shanghai")
    assert Settings.from_env().tz.key == "Asia/Shanghai"
