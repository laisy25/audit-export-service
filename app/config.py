"""运行期配置：全部来自环境变量，仓库内不出现任何密钥。

约定（与客户统一技术约定一致）：
- 只从环境变量读取，不在代码里写死连接串 / 桶名 / 密钥；
- 解析失败一律在进程启动时炸掉（fail fast），不带着可疑值跑业务。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta
from zoneinfo import ZoneInfo


class ConfigError(RuntimeError):
    """配置非法：启动即失败，避免把错误配置带上生产。"""


def _env_str(name: str, default: str | None = None, *, required: bool = False) -> str:
    raw = os.environ.get(name, default)
    if raw is None or (required and raw.strip() == ""):
        raise ConfigError(f"缺少环境变量 {name}")
    return raw


def _env_int(name: str, default: int, *, minimum: int = 0, maximum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        value = default
    else:
        try:
            value = int(raw.strip())
        except ValueError as exc:
            raise ConfigError(f"环境变量 {name} 必须是整数，当前 {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"环境变量 {name} 不能小于 {minimum}，当前 {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"环境变量 {name} 不能大于 {maximum}，当前 {value}")
    return value


def _env_str_list(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    storage_root: str
    timezone: str
    link_ttl: timedelta
    link_signing_key: str
    download_limit: int
    max_range_days: int
    page_size: int
    max_export_rows: int
    max_reason_chars: int
    min_reason_chars: int
    clock_skew: timedelta
    worker_poll_seconds: float
    worker_stale_seconds: int
    worker_max_attempts: int
    cors_origins: tuple[str, ...]

    @property
    def tz(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except Exception as exc:  # pragma: no cover - 只在时区名写错时触发
            raise ConfigError(f"未知时区 {self.timezone}") from exc

    @classmethod
    def from_env(cls) -> "Settings":
        timezone = _env_str("AUDIT_TIMEZONE", "Asia/Shanghai")
        try:
            ZoneInfo(timezone)
        except Exception as exc:
            raise ConfigError(f"未知时区 {timezone}") from exc

        link_ttl_minutes = _env_int("AUDIT_LINK_TTL_MINUTES", 15, minimum=1, maximum=24 * 60)
        signing_key = _env_str("AUDIT_LINK_SIGNING_KEY", required=True)
        if len(signing_key) < 16:
            raise ConfigError("AUDIT_LINK_SIGNING_KEY 至少 16 个字符")
        if signing_key == "change-me-in-production-0000":
            raise ConfigError("AUDIT_LINK_SIGNING_KEY 仍是示例值，请换成随机串")
        return cls(
            database_url=_env_str("AUDIT_DATABASE_URL", required=True),
            # 私有对象存储的本地等价实现根目录；生产替换为 S3 兼容适配器，不改调用方
            storage_root=_env_str("AUDIT_STORAGE_ROOT", "./var/private-exports"),
            timezone=timezone,
            link_ttl=timedelta(minutes=link_ttl_minutes),
            link_signing_key=signing_key,
            # 下载次数与有效期的两个数字都来自配置，验收口径（3 次 / 15 分钟）只是默认值
            download_limit=_env_int("AUDIT_DOWNLOAD_LIMIT", 3, minimum=1, maximum=100),
            max_range_days=_env_int("AUDIT_MAX_RANGE_DAYS", 31, minimum=1, maximum=366),
            page_size=_env_int("AUDIT_PAGE_SIZE", 200, minimum=1, maximum=5000),
            max_export_rows=_env_int("AUDIT_MAX_EXPORT_ROWS", 50000, minimum=1),
            max_reason_chars=_env_int("AUDIT_MAX_REASON_CHARS", 500, minimum=20),
            min_reason_chars=_env_int("AUDIT_MIN_REASON_CHARS", 10, minimum=1),
            clock_skew=timedelta(seconds=_env_int("AUDIT_CLOCK_SKEW_SECONDS", 60, minimum=0)),
            worker_poll_seconds=float(_env_int("AUDIT_WORKER_POLL_MS", 2000, minimum=200)) / 1000.0,
            worker_stale_seconds=_env_int("AUDIT_WORKER_STALE_SECONDS", 300, minimum=30),
            worker_max_attempts=_env_int("AUDIT_WORKER_MAX_ATTEMPTS", 3, minimum=1, maximum=10),
            cors_origins=_env_str_list("AUDIT_CORS_ORIGINS"),
        )
