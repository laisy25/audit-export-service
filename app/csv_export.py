"""CSV 生成（含分页页脚水印）。

用标准库 csv 而不是 f-string 拼串：审计明细里的动作名/目标名可能来自外部输入，
拼串会导致引号注入，csv.writer 负责转义。

编码用 utf-8-sig：客户是 Windows + Excel 环境，带 BOM 双击打开中文不乱码。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Iterable
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from app.models import AuditLog
from app.watermark import Watermark

BOM = "\ufeff"

COLUMNS = [
    "occurred_at",
    "actor_id",
    "actor_name",
    "action",
    "target_type",
    "target_id",
    "correlation_id",
    "detail",
    "watermark",
]


@dataclass(frozen=True, slots=True)
class ExportPayload:
    data: bytes
    row_count: int
    page_count: int
    page_size: int
    sha256: str


def _detail_text(detail: dict | None) -> str:
    if not detail:
        return ""
    return json.dumps(detail, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _row_cells(row: AuditLog, tz: ZoneInfo) -> list[str]:
    return [
        row.occurred_at.astimezone(tz).isoformat(),
        str(row.actor_id) if row.actor_id else "",
        row.actor_name or "",
        row.action,
        row.target_type,
        row.target_id or "",
        str(row.correlation_id) if row.correlation_id else "",
        _detail_text(row.detail),
        "",
    ]


def build_export(
    rows: Iterable[AuditLog],
    *,
    watermark: Watermark,
    page_size: int,
    total_rows: int | None = None,
) -> ExportPayload:
    """按 page_size 切页，每页末尾追加页脚行。

    total_rows 由调用方先 COUNT 出来；不传就退化为"边写边数"（页脚里的总页数会失真，
    因此生成任务永远是先 COUNT 再调用）。
    """
    if page_size <= 0:
        raise ValueError("page_size 必须为正")
    if total_rows is None:
        rows = list(rows)
        total_rows = len(rows)
    # 0 行也要有 1 页：空白导出同样要带水印，否则等于交出一份无归属的空文件
    total_pages = max(1, -(-total_rows // page_size))

    buffer = io.StringIO(newline="")
    buffer.write(BOM)
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(COLUMNS)

    page = 1
    page_rows = 0
    for row in rows:
        writer.writerow(_row_cells(row, watermark.tz))
        page_rows += 1
        if page_rows == page_size:
            writer.writerow(
                watermark.footer_row(
                    COLUMNS, page=page, total_pages=total_pages, page_rows=page_rows, total_rows=total_rows
                )
            )
            page += 1
            page_rows = 0
    # 收尾页（含 0 行的情况）
    if page_rows > 0 or total_rows == 0:
        writer.writerow(
            watermark.footer_row(
                COLUMNS, page=page, total_pages=total_pages, page_rows=page_rows, total_rows=total_rows
            )
        )

    data = buffer.getvalue().encode("utf-8")
    return ExportPayload(
        data=data,
        row_count=total_rows,
        page_count=total_pages,
        page_size=page_size,
        sha256=hashlib.sha256(data).hexdigest(),
    )


def parse_footers(data: bytes) -> list[list[str]]:
    """给测试与验收用：把页脚行解析出来。"""
    text = data.decode("utf-8-sig")
    return [
        cells
        for cells in csv.reader(io.StringIO(text))
        if cells and cells[0] == "#PAGE-FOOTER"
    ]
