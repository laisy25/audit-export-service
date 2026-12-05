"""worker 进程入口：轮询队列生成导出文件。

    python -m app.worker --once        # 只处理一轮（演示 / cron 调度用）
    python -m app.worker               # 常驻轮询

与 API 进程分开部署：生成是 CPU + IO 密集的活，和请求处理抢同一批进程会拖慢列表接口。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import sys

from app import db, exporter
from app.clock import SystemClock
from app.config import Settings
from app.storage import LocalPrivateStorage


def _worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="审计导出生成 worker")
    parser.add_argument("--once", action="store_true", help="只跑一轮（处理队列里当前可领的任务）")
    parser.add_argument("--max-jobs", type=int, default=0, help="--once 模式下最多处理几个任务（0=直到队列空）")
    parser.add_argument("--worker-id", default=None)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    settings = Settings.from_env()
    db.configure(settings.database_url)
    storage = LocalPrivateStorage(settings.storage_root)
    clock = SystemClock()
    worker_id = args.worker_id or _worker_id()

    processed = 0
    while True:
        with db.session_scope() as session:
            outcome = exporter.run_once(
                session,
                settings=settings,
                clock=clock,
                storage=storage,
                worker_id=worker_id,
            )
        if outcome is None:
            if args.once:
                break
            # 空队列：睡一轮再问，避免把数据库打满
            import time

            time.sleep(settings.worker_poll_seconds)
            continue

        processed += 1
        print(
            json.dumps(
                {
                    "job_id": str(outcome.job.id),
                    "request_no": outcome.request.request_no,
                    "status": outcome.job.status,
                    "attempts": outcome.job.attempts,
                    "rows": outcome.job.row_count,
                    "pages": outcome.job.page_count,
                    "bytes": outcome.job.byte_size,
                    "error": outcome.job.error_code,
                    "worker": worker_id,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        if args.once and args.max_jobs and processed >= args.max_jobs:
            break
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
