# 验收 → 用例 → 证据 对照

三条验收标准逐条对应到可复跑的用例与实测产物。

| # | 验收原文 | 实现位置 | 用例 | 证据 |
| --- | --- | --- | --- | --- |
| 1 | 申请人自己审批返回 403（测试通过） | `app/service.py::decide`（身份判断先于状态判断）+ `ck_export_no_self_approval` | `tests/test_approval.py::test_approver_cannot_approve_own_request`、`tests/test_approval.py::test_self_approval_blocked_even_for_admin_role`、`tests/test_models_constraints.py::test_self_approval_rejected_by_database`、`tests/test_api.py::test_self_approval_is_403_and_audited` | `evidence/http-transcript.txt`（`< 403` + `self_approval_denied`）、`evidence/tests.txt` |
| 2 | 时间范围超过 31 天的申请被拒绝（测试通过） | `app/service.py::validate_range` + `ck_export_range_span` | `tests/test_request.py::test_31_days_plus_one_second_is_rejected`、`tests/test_request.py::test_31_days_is_accepted`、`tests/test_models_constraints.py::test_range_span_limit_is_31_days`、`tests/test_api.py::test_range_over_31_days_is_422` | `evidence/http-transcript.txt`（`< 422` + `span_seconds=2762999 / limit_seconds=2678400`）、`evidence/tests.txt` |
| 3 | 下载链接第 4 次访问或 15 分钟后失效（测试通过） | `app/service.py::consume_download` 的单条条件 UPDATE + `ck_link_count` | `tests/test_download.py::test_fourth_download_is_rejected`、`tests/test_download.py::test_expired_after_fifteen_minutes`、`tests/test_download.py::test_concurrent_downloads_never_exceed_three`、`tests/test_download.py::test_fourteenth_minute_still_works`、`tests/test_api.py::test_full_download_flow`、`tests/test_api.py::test_download_expires_after_15_minutes_via_http` | `evidence/http-transcript.txt`（3×`< 200` 后 `< 410 download_link_exhausted`，再 `< 410 download_link_expired`）、`evidence/tests.txt` |

## 支撑性设计（验收之外，客户会看的部分）

| 关注点 | 用例 |
| --- | --- |
| 申请/审批/下载都写审计 | `tests/test_request.py::test_request_writes_audit_record`、`tests/test_approval.py::test_self_approval_denial_is_audited`、`tests/test_download.py::test_each_download_is_audited` |
| 审计只追加 + 哈希链 | `tests/test_models_constraints.py::test_audit_log_update_is_blocked_by_trigger`、`tests/test_audit_chain.py::test_detects_tampered_hash`、`tests/test_audit_chain.py::test_concurrent_appends_do_not_fork_the_chain` |
| 文件名与每页页脚水印 | `tests/test_generation.py::test_filename_carries_watermark`、`tests/test_generation.py::test_csv_has_header_and_one_footer_per_page`、`tests/test_watermark.py` 全文件 |
| 数据范围（org / 站点） | `tests/test_scope.py` 全文件、`tests/test_api.py::test_list_hides_other_org` |
| 异步任务并发与故障 | `tests/test_generation.py::test_only_one_worker_claims_each_job`、`test_stale_running_job_is_requeued`、`test_retry_exhaustion_marks_job_failed`、`test_storage_failure_marks_failed_and_writes_audit`、`test_second_run_is_idempotent` |
| 迁移可回滚 | `tests/test_migration.py`（upgrade → downgrade → upgrade，独立库） |
| 配置边界 | `tests/test_config.py`（缺项/越界/示例密钥一律启动失败） |

## 产物清单

| 文件 | 内容 |
| --- | --- |
| `evidence/tests.txt` | `python -m pytest` 全量输出，末行 `147 passed, 1 warning in 34.30s` |
| `evidence/http-transcript.txt` | 真实 uvicorn + 真实 PostgreSQL 上的请求/响应转录（含 403/422/409/410/404/401） |
| `evidence/pg-ddl.sql` | `pg_dump --schema-only` 的实际表结构（CHECK、唯一索引、触发器都在里面） |
| `evidence/pg-version.txt` | `select version()`：PostgreSQL 16.9 |

复跑：

```bash
python -m pytest                                  # 147 用例
python scripts/collect_evidence.py                # 重新生成上面四个文件
```
