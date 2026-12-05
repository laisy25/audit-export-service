"""在真实 uvicorn 上跑一遍验收路径，把请求/响应写进 evidence/http-transcript.txt。

    AUDIT_DATABASE_URL=... AUDIT_LINK_SIGNING_KEY=... python scripts/http_demo.py

不是 mock：起真进程、发真 HTTP、读真数据库、落真文件。
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

import httpx
from sqlalchemy import create_engine, text

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from app import audit, db  # noqa: E402
from app.clock import SystemClock  # noqa: E402
from app.config import Settings  # noqa: E402

EVIDENCE = REPO / "evidence"
TRANSCRIPT = EVIDENCE / "http-transcript.txt"

ORG = uuid.UUID("11111111-1111-4111-8111-111111111111")
SITE = uuid.UUID("aaaaaaa1-aaaa-4aaa-8aaa-aaaaaaaaaaa1")
ZHANG = uuid.UUID("aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa")
LI = uuid.UUID("aaaaaaaa-2222-4222-8222-aaaaaaaaaaaa")
WANG = uuid.UUID("aaaaaaaa-3333-4333-8333-aaaaaaaaaaaa")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def server_version(database_url: str) -> str:
    engine = create_engine(database_url)
    try:
        with engine.connect() as conn:
            return str(conn.execute(text("SHOW server_version")).scalar())
    finally:
        engine.dispose()


def headers_for(actor_id: uuid.UUID, name: str, role: str = "auditor") -> dict[str, str]:
    return {
        "X-Actor-Id": str(actor_id),
        "X-Actor-Name": quote(name, safe=""),
        "X-Actor-Role": role,
        "X-Actor-Org": str(ORG),
    }


class Recorder:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client
        self.lines: list[str] = []

    def call(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict | None = None,
        label: str = "",
        stream: bool = False,
    ) -> httpx.Response:
        payload = "" if json_body is None else json.dumps(json_body, ensure_ascii=False)
        self.lines.append(f"\n$ {method} {path}" + (f"    # {label}" if label else ""))
        if headers:
            shown = {k: v for k, v in headers.items() if k in ("X-Actor-Name", "X-Actor-Role")}
            if shown:
                self.lines.append("  headers: " + json.dumps(shown, ensure_ascii=False))
        if payload:
            self.lines.append("  body:    " + payload)
        started = time.perf_counter()
        response = self.client.request(method, path, headers=headers, json=json_body)
        elapsed = (time.perf_counter() - started) * 1000
        self.lines.append(f"< {response.status_code} ({elapsed:.0f} ms)")
        if stream and response.status_code == 200:
            for key in (
                "content-type",
                "content-disposition",
                "x-export-download-no",
                "x-export-download-remaining",
                "x-export-content-sha256",
            ):
                self.lines.append(f"  {key}: {response.headers.get(key)}")
            body = response.text
            self.lines.append("  bytes:   " + str(len(response.content)))
            self.lines.append("  --- 文件前 6 行 ---")
            for line in body.splitlines()[:6]:
                self.lines.append("  | " + line)
        else:
            try:
                self.lines.append("  " + json.dumps(response.json(), ensure_ascii=False)[:520])
            except Exception:
                self.lines.append("  " + response.text[:200])
        return response


def seed_rows(settings: Settings) -> None:
    """准备 7 条虚构的审计记录作为导出内容（全部假数据，无真实个人信息）。"""
    engine = create_engine(settings.database_url)
    with engine.begin() as conn:
        # audit_log 有"禁止 UPDATE/DELETE"的触发器（演示前置清理只能 TRUNCATE）
        conn.execute(
            text(
                "TRUNCATE audit_log, audit_export_link, audit_export_job, audit_export_request "
                "RESTART IDENTITY CASCADE"
            )
        )
    engine.dispose()

    db.configure(settings.database_url)
    clock = SystemClock()
    with db.session_scope() as session:
        for index in range(7):
            audit.record(
                session,
                actor=None,
                actor_id=WANG,
                actor_name="王五",
                action="document.read",
                target_type="document",
                target_id=f"doc-{index + 1:03d}",
                org_id=ORG,
                site_id=SITE,
                occurred_at=clock.now() - timedelta(minutes=115 - index * 5),
                detail={"index": index + 1, "result": "ok", "site": "一号馆"},
            )


def main() -> int:
    settings = Settings.from_env()
    port = int(os.environ.get("AUDIT_DEMO_PORT") or free_port())
    seed_rows(settings)
    EVIDENCE.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(REPO)
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:create_app",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(REPO),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    # trust_env=False：本机回环不要走环境里的代理，否则 HTTP_PROXY 的解析会先炸
    client_kwargs = {"base_url": base, "timeout": 20.0, "trust_env": False}
    try:
        with httpx.Client(**client_kwargs) as probe:
            for _ in range(100):
                try:
                    if probe.get("/healthz").status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.1)
            else:  # pragma: no cover
                raise RuntimeError("uvicorn 没起来")

        lines: list[str] = [
            "# 审计导出：真实 HTTP 转录",
            f"# 服务：uvicorn(app.main:create_app --factory) @ {base}",
            f"# 数据库：PostgreSQL {server_version(settings.database_url)}（同一实例上跑的是真实表与真实约束）",
            "# 数据：全部为虚构的测试数据，不含任何真实个人信息或企业信息",
            "# 参与者：张三(auditor，申请人) / 李四(auditor，审批人) / 王五(member)",
        ]
        clock = SystemClock()
        base_range = {
            "range_from": (clock.now() - timedelta(hours=4)).isoformat(),
            "range_to": (clock.now() - timedelta(minutes=30)).isoformat(),
            "site_id": str(SITE),
            "reason": "季度合规抽查：核对近四小时的文档访问记录",
        }

        with httpx.Client(**client_kwargs) as raw:
            rec = Recorder(raw)

            rec.call("GET", "/healthz", label="存活探针")
            rec.call(
                "POST",
                "/api/audit/exports",
                headers=headers_for(ZHANG, "张三"),
                json_body={
                    **base_range,
                    "range_from": (clock.now() - timedelta(days=32)).isoformat(),
                    "site_id": None,
                },
                label="验收 2：范围超 31 天",
            )
            created = rec.call(
                "POST",
                "/api/audit/exports",
                headers=headers_for(ZHANG, "张三"),
                json_body=base_range,
                label="张三提交导出申请",
            )
            request_id = created.json()["id"]

            rec.call(
                "POST",
                f"/api/audit/exports/{request_id}/approval",
                headers=headers_for(ZHANG, "张三"),
                json_body={"decision": "approve"},
                label="验收 1：申请人自己审批",
            )
            rec.call(
                "POST",
                f"/api/audit/exports/{request_id}/approval",
                headers=headers_for(WANG, "王五", role="member"),
                json_body={"decision": "approve"},
                label="普通成员不能审批",
            )
            rec.call(
                "POST",
                f"/api/audit/exports/{request_id}/approval",
                headers=headers_for(LI, "李四"),
                json_body={"decision": "approve", "note": "同意，仅限一号馆"},
                label="李四审批通过",
            )

            worker = subprocess.run(
                [sys.executable, "-m", "app.worker", "--once", "--worker-id", "demo-worker"],
                cwd=str(REPO),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            rec.lines.append("\n$ python -m app.worker --once    # 真实 worker 进程消费队列")
            rec.lines.append("  " + (worker.stdout.strip() or worker.stderr.strip()))

            detail = rec.call(
                "GET",
                f"/api/audit/exports/{request_id}",
                headers=headers_for(ZHANG, "张三"),
                label="生成完成，详情里带限次限时链接",
            )
            download_url = detail.json()["download"]["url"]

            for attempt in range(1, 4):
                rec.call(
                    "GET",
                    download_url,
                    headers=headers_for(ZHANG, "张三"),
                    label=f"第 {attempt} 次下载",
                    stream=True,
                )
            rec.call(
                "GET",
                download_url,
                headers=headers_for(ZHANG, "张三"),
                label="验收 3：第 4 次下载",
            )

            # 有效期分支：把整条链接的时间整体前移（ck_link_expiry 要求 expires_at > created_at，
            # 所以不能只把 expires_at 挪到过去）
            engine = create_engine(settings.database_url)
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE audit_export_link SET "
                        "created_at = now() - interval '20 minutes', "
                        "expires_at = now() - interval '1 minute'"
                    )
                )
            engine.dispose()
            rec.call(
                "GET",
                download_url,
                headers=headers_for(ZHANG, "张三"),
                label="验收 3：有效期已过（把链接时间整体前移 20 分钟）",
            )

            rec.call(
                "GET",
                f"/api/audit/exports/{uuid.uuid4()}",
                headers=headers_for(ZHANG, "张三"),
                label="不存在的申请",
            )
            rec.call("POST", "/api/audit/exports", json_body=base_range, label="未认证")
            logs = rec.call(
                "GET",
                "/api/audit/logs",
                headers=headers_for(ZHANG, "张三"),
                label="本次申请的全部审计记录（哈希链）",
            )
            actions = [item["action"] for item in logs.json()["items"]]
            items = logs.json()["items"]
            chain_ok = all(
                item["prev_hash"] == prev["record_hash"] for prev, item in zip(items, items[1:])
            )
            lines.extend(rec.lines)
            lines.append("\n# —— 本次申请的审计动作序列（含上文每一次被拒绝的尝试）——")
            lines.append("  " + " -> ".join(actions))
            lines.append(
                "  链校验: " + ("OK（每条 prev_hash 等于上一条 record_hash）" if chain_ok else "BROKEN")
            )

        TRANSCRIPT.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        print(f"transcript -> {TRANSCRIPT}")
        print("\n".join(lines[:6]))
        return 0
    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover
            server.kill()


if __name__ == "__main__":
    raise SystemExit(main())
