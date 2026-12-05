"""水印：文件名、页脚、Content-Disposition。"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.watermark import (
    FOOTER_MARKER,
    Watermark,
    content_disposition,
    filename_for,
    slugify,
)

TZ = timezone(timedelta(hours=8))
AT = datetime(2026, 12, 6, 2, 0, 0, tzinfo=TZ)
COLS = ["a", "b", "c"]


def make_watermark(name: str = "张三", rid: str | None = None) -> Watermark:
    return Watermark(
        request_no="EX-20261206-1a2b3c4d",
        requester_id=rid or "11111111-2222-3333-4444-555555555555",
        requester_name=name,
        requested_at=AT,
        tz=TZ,
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("张三", "requester"),
        ("Alice Chen", "alice-chen"),
        ("  Bob  ", "bob"),
        ("José Álvarez", "jose-alvarez"),
        ("", "requester"),
        ("--", "requester"),
    ],
)
def test_slugify(name, expected):
    assert slugify(name) == expected


def test_slugify_is_bounded():
    assert len(slugify("x" * 100)) <= 24


def test_filename_contains_request_no_and_slug():
    name = filename_for(make_watermark())
    assert name == "audit-export-EX-20261206-1a2b3c4d-requester-666ff6-20261205T180000Z.csv"


def test_filename_hash_separates_same_name_users():
    first = filename_for(make_watermark(rid="aaaaaaaa-0000-0000-0000-000000000000"))
    second = filename_for(make_watermark(rid="bbbbbbbb-0000-0000-0000-000000000000"))
    assert first != second


def test_footer_text_carries_all_parts():
    text = make_watermark().footer_text(page=2, total_pages=4, page_rows=200, total_rows=820)
    assert "申请人=张三" in text
    assert "11111111" in text
    assert "申请时间=2026-12-06 02:00:00+0800" in text
    assert "导出号=EX-20261206-1a2b3c4d" in text
    assert "第2/4页" in text
    assert "本页200行/共820行" in text


def test_footer_row_shape():
    row = make_watermark().footer_row(COLS, page=1, total_pages=1, page_rows=0, total_rows=0)
    assert len(row) == len(COLS)
    assert row[0] == FOOTER_MARKER
    assert row[1] == ""
    assert "张三" in row[-1]


def test_footer_marker_is_csv_safe():
    assert FOOTER_MARKER.startswith("#")
    assert "," not in FOOTER_MARKER


def test_content_disposition_has_both_names():
    header = content_disposition("audit-export-EX-1-requester-666ff6-20261205T180000Z.csv")
    assert header.startswith("attachment; filename=")
    assert "filename*=UTF-8''" in header


def test_content_disposition_percent_encodes_non_ascii():
    header = content_disposition("审计导出-张三.csv")
    assert "filename*=UTF-8''%E5%AE%A1%E8%AE%A1" in header


def test_watermark_time_is_local_in_footer_and_utc_in_filename():
    wm = make_watermark()
    footer = wm.footer_text(page=1, total_pages=1, page_rows=1, total_rows=1)
    assert "2026-12-06 02:00:00+0800" in footer
    assert "20261205T180000Z" in filename_for(wm)
