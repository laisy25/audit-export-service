# 审计导出（申请 · 审批 · 水印 · 限次限时下载）

会员空间平台数据底座里的「审计日志」模块子集：把审计记录安全地导出成 CSV。
本仓库只包含本单范围（`S2-AUDIT-007`），依赖的身份与数据范围来自 `S2-IAM`，
这里用**接口桩**先跑通（见 `app/iam.py`），上线替换一个类即可。

- 交付：PR <https://github.com/laisy25/audit-export-service/pull/1>
- 实测：`147 passed`（真实 PostgreSQL 16.9，`evidence/tests.txt`）、
  真实 uvicorn 上的 HTTP 转录 `evidence/http-transcript.txt`、
  实际表结构 `evidence/pg-ddl.sql`、数据库版本 `evidence/pg-version.txt`
- 技术栈：Python 3.11+ / FastAPI / SQLAlchemy 2 / Alembic / PostgreSQL 16
- 数据：全部为虚构的测试数据，不含任何真实个人信息或企业信息
- 依赖：无境外第三方 SDK、无外网回调

## 目录

```
app/config.py         环境变量解析（含验收口径的参数：3 次 / 15 分钟 / 31 天）
app/clock.py          可注入时钟（有效期的测试不需要 sleep）
app/models.py         4 张表 + 全部数据库约束
app/iam.py            S2-IAM 接口桩：Principal / 角色 / 数据范围
app/audit.py          审计记录写入（只追加 + 哈希链）
app/service.py        用例：申请 / 审批 / 发链接 / 消费下载
app/exporter.py       异步生成：领任务 / 生成 CSV / 落私有存储 / 重试收口
app/worker.py         worker 进程入口
app/api.py            HTTP 路由
app/storage.py        私有对象存储协议 + 本地等价实现
app/watermark.py      文件名与页脚水印
app/csv_export.py     CSV 生成（分页 + 页脚注入）
migrations/           Alembic（含禁止 UPDATE/DELETE 的触发器）
tests/                147 个用例，跑真实 PostgreSQL 16
scripts/              证据收集（HTTP 转录 / pytest / DDL / 版本）
evidence/             实测产物
```

## 运行

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt

export AUDIT_DATABASE_URL='postgresql+psycopg://postgres@127.0.0.1:5432/audit_export'
export AUDIT_LINK_SIGNING_KEY="$(python -c 'import secrets;print(secrets.token_urlsafe(32))')"
export AUDIT_STORAGE_ROOT=./var/private-exports

python -m alembic upgrade head
python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8093
python -m app.worker            # 另一个终端：消费生成队列
```

所有配置只从环境变量读，变量清单见 `.env.example`。
`AUDIT_LINK_SIGNING_KEY` 是下载链接的签名密钥，**换掉即全量旧链接失效**。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/audit/exports` | 提交导出申请（原因必填，范围 ≤ 31 天） |
| GET | `/api/audit/exports` | 本 org 的申请列表（分页） |
| GET | `/api/audit/exports/{id}` | 详情；就绪后含限次限时下载链接 |
| POST | `/api/audit/exports/{id}/approval` | 审批：`{"decision": "approve" \| "reject", "note": "..."}` |
| GET | `/api/audit/exports/{id}/download?token=` | 下载（15 分钟内、最多 3 次） |
| GET | `/api/audit/logs` | 审计记录（可按 `request_id` 过滤） |
| GET | `/healthz` | 存活探针 |

错误统一为 `{"error": {"code", "message", "details"}}`，code 是稳定标识：

| code | HTTP | 含义 |
| --- | --- | --- |
| `unauthenticated` | 401 | 缺少/错误的认证声明 |
| `role_denied` | 403 | 不是审计员/管理员 |
| `scope_denied` | 403 | org 或站点不在数据范围内 |
| `self_approval_denied` | 403 | 申请人自己审批 |
| `download_forbidden` | 403 | 拿别人的链接下载 |
| `not_found` | 404 | 申请或链接不存在（越权也返回这个，避免探测） |
| `state_conflict` | 409 | 已审批的申请再次审批 |
| `export_not_ready` | 409 | 生成未完成 |
| `range_too_long` | 422 | 范围超过 31 天 |
| `range_invalid` / `range_in_future` | 422 | 起止顺序错 / 结束时间在未来 |
| `reason_too_short` / `reason_too_long` | 422 | 原因不在 10–500 字 |
| `download_link_expired` | 410 | 超过 15 分钟 |
| `download_link_exhausted` | 410 | 已用满 3 次 |
| `download_link_revoked` | 410 | 链接被回收 |

## 三条验收的复跑方式

```bash
export AUDIT_TEST_DATABASE_URL='postgresql+psycopg://postgres@127.0.0.1:5432/audit_export_test'
python -m pytest
python -m pytest tests/test_approval.py -k self_approval        # 验收 1
python -m pytest tests/test_request.py  -k 31_days              # 验收 2
python -m pytest tests/test_download.py -k "fourth or expired"   # 验收 3
```

实测：`147 passed, 1 warning in 34.30s`（`evidence/tests.txt`）。
HTTP 侧另有真实 uvicorn 转录：`evidence/http-transcript.txt`
（403 → 422 → 201 → 200 → 3×200 → 410 → 410 → 404 → 401）。

## 与 S2-IAM 的对接点

`app/iam.py` 只暴露一个协议方法：

```python
class PrincipalProvider(Protocol):
    def resolve(self, request) -> Principal: ...
```

上线把 `HeaderPrincipalProvider`（联调用，从 `X-Actor-*` 头取）换成 S2-IAM 的实现
（验 JWT + 查用户/角色/数据范围）即可，业务代码与测试都不用改。
`Principal` 需要的字段：`id / name / role / org_ids / primary_org_id / site_ids`；
`site_ids=None` 表示不受站点限制。

## 不含

- 不实现导出内容的脱敏策略（本单导出的是审计记录本身，字段已在写入侧受控）
- 不实现 S3 适配器（协议已定，见 `docs/design.md` 的替换说明）
- 不做定时导出、邮件推送、Excel/xlsx 格式
