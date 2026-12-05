"""水印：文件名 + 每页页脚。

CSV 没有真正的"页"，但导出是要发给人看的：这里按固定行数切页（默认 200 行/页），
每页末尾追加一行 `#PAGE-FOOTER`，里面写申请人、申请时间、导出号、页码与行数。
这样即便有人把某个片段截图 / 转发，也还留着归属信息。

文件名同样带水印：`audit-export-<导出号>-<申请人标识>-<UTC 时间>.csv`。
申请人姓名在文件名里转成 ASCII slug（避免各系统对非 ASCII 文件名的处理差异），
完整中文姓名照样出现在页脚与 Content-Disposition 的 filename* 里。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

FOOTER_MARKER = "#PAGE-FOOTER"
_TS_FMT = "%Y%m%dT%H%M%SZ"


def slugify(name: str, *, max_len: int = 24) -> str:
    """NFKD 去音标 → ASCII 字母数字，中文名会退化成 hash 前缀，仍能唯一定位到人。"""
    normalized = unicodedata.normalize("NFKD", name or "")
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", ascii_only).strip("-").lower()
    if not slug:
        slug = "requester"
    return slug[:max_len].strip("-") or "requester"


@dataclass(frozen=True, slots=True)
class Watermark:
    """水印内容在申请审批通过的那一刻就该冻结，之后不再随用户改名而变。"""

    request_no: str
    requester_id: str
    requester_name: str
    requested_at: datetime
    tz: ZoneInfo

    @property
    def requested_at_local(self) -> datetime:
        return self.requested_at.astimezone(self.tz)

    def footer_text(self, *, page: int, total_pages: int, page_rows: int, total_rows: int) -> str:
        stamp = self.requested_at_local.strftime("%Y-%m-%d %H:%M:%S%z")
        return (
            f"申请人={self.requester_name}({self.requester_id[:8]})"
            f" 申请时间={stamp}"
            f" 导出号={self.request_no}"
            f" 第{page}/{total_pages}页"
            f" 本页{page_rows}行/共{total_rows}行"
        )

    def footer_row(
        self,
        columns: list[str],
        *,
        page: int,
        total_pages: int,
        page_rows: int,
        total_rows: int,
    ) -> list[Any]:
        text = self.footer_text(
            page=page, total_pages=total_pages, page_rows=page_rows, total_rows=total_rows
        )
        row: list[Any] = [""] * len(columns)
        row[0] = FOOTER_MARKER
        row[-1] = text
        return row

    def slug(self) -> str:
        return slugify(self.requester_name)

    def subtitle(self) -> str:
        """页脚之外，落在文件名里的时间用 UTC，避免跨时区看文件名产生歧义。"""
        return self.requested_at.astimezone(ZoneInfo("UTC")).strftime(_TS_FMT)


def filename_for(watermark: Watermark) -> str:
    digest = hashlib.sha256(watermark.requester_id.encode("utf-8")).hexdigest()[:6]
    return f"audit-export-{watermark.request_no}-{watermark.slug()}-{digest}-{watermark.subtitle()}.csv"


def content_disposition(filename: str) -> str:
    """同时给 filename 与 filename*：老客户端拿 ASCII 名，新客户端拿原名。"""
    ascii_name = filename.encode("ascii", "ignore").decode("ascii") or "audit-export.csv"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}"
