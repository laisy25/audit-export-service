"""一键收集证据：HTTP 转录、pytest 全量输出、DDL、数据库版本。

    AUDIT_DATABASE_URL=... AUDIT_LINK_SIGNING_KEY=... python scripts/collect_evidence.py

产物都在 evidence/ 下，schema 先迁移到 head 再跑，保证"证据来自当前代码"。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
EVIDENCE = REPO / "evidence"


def run(cmd: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(REPO),
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def write(name: str, content: str) -> None:
    path = EVIDENCE / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    print(f"  -> evidence/{name} ({len(content)} bytes)")


def main() -> int:
    database_url = os.environ.get("AUDIT_DATABASE_URL")
    if not database_url:
        print("缺少 AUDIT_DATABASE_URL", file=sys.stderr)
        return 2
    if not os.environ.get("AUDIT_LINK_SIGNING_KEY"):
        print("缺少 AUDIT_LINK_SIGNING_KEY", file=sys.stderr)
        return 2

    print("[1/4] alembic upgrade head")
    result = run([sys.executable, "-m", "alembic", "upgrade", "head"])
    if result.returncode != 0:
        print(result.stdout + result.stderr, file=sys.stderr)
        return 1

    print("[2/4] HTTP 转录（真实 uvicorn + 真实 PG）")
    result = run([sys.executable, "scripts/http_demo.py"])
    print(result.stdout.strip() or result.stderr.strip())
    if result.returncode != 0:
        print(result.stderr, file=sys.stderr)
        return 1

    print("[3/4] pytest 全量")
    result = run([sys.executable, "-m", "pytest"], env={"PYTHONPATH": str(REPO)})
    output = result.stdout + result.stderr
    if result.returncode != 0:
        print(output, file=sys.stderr)
        return 1
    write("tests.txt", output)

    print("[4/4] DDL 与数据库版本")
    psql = Path(os.environ.get("AUDIT_PSQL", "psql"))
    pg_dump = Path(os.environ.get("AUDIT_PG_DUMP", "pg_dump"))
    # pg_dump / psql 只认 libpq URL，去掉 SQLAlchemy 的驱动后缀
    pg_url = database_url.replace("postgresql+psycopg://", "postgresql://")
    dump = run([str(pg_dump), "--schema-only", "--no-owner", "--no-privileges", pg_url])
    if dump.returncode != 0:
        print(dump.stderr, file=sys.stderr)
        return 1
    write("pg-ddl.sql", dump.stdout)

    # psql 的参数必须写在库名之前，否则库名之后的开关会被忽略
    version = run([str(psql), "-t", "-A", "-c", "select version();", pg_url])
    write("pg-version.txt", (version.stdout or version.stderr).strip() + "\n")

    print("\n证据已生成：")
    for path in sorted(EVIDENCE.glob("*")):
        print(f"  {path.name:24s} {path.stat().st_size:>8d} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
