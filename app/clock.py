"""可注入时钟。

有效期 (15 分钟) 与"第 4 次访问"这两条验收如果直接读系统时间，测试只能 sleep，
既慢又会在 CI 上抖动。这里把时间做成依赖：生产用 SystemClock，测试用 FixedClock。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    """UTC、带时区，避免 naive datetime 落库后被数据库按本地时区解释。"""

    __slots__ = ()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FixedClock:
    """测试与演示用：可前进、可回拨。"""

    __slots__ = ("_now",)

    def __init__(self, at: datetime) -> None:
        if at.tzinfo is None:
            raise ValueError("FixedClock 需要带时区的 datetime")
        self._now = at

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs: float) -> datetime:
        self._now = self._now + timedelta(**kwargs)
        return self._now

    def set(self, at: datetime) -> datetime:
        if at.tzinfo is None:
            raise ValueError("FixedClock 需要带时区的 datetime")
        self._now = at
        return self._now
