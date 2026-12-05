# 设计说明：审计导出的四条红线

本单的难点不在"生成一个 CSV"，而在四件事同时成立：
**谁都不能自审自批、范围不能超 31 天、链接只能用 3 次 / 15 分钟、每一步都留痕**。
下面按"判断 → 为什么 → 怎么验证"写。

## 1. 状态机

```
                    ┌──────────── reject ──────────► rejected
                    │
pending_approval ───┴── approve ──► approved ──► generating ──► ready
                                        │              │
                                        └──────────────┴──► failed
```

- 审批用 `SELECT ... FOR UPDATE` 锁申请行：两个审批人同时点，只有一个能改状态，另一个拿到 `409 state_conflict`。
- `approved` 时创建 job（`uq_export_job_request` 保证一单最多一个任务），worker 领走后进入 `generating`。
- 生成失败进 `failed`，不自动回到 `approved`：失败原因已写审计，重试由人重新发起申请，避免"无限重试"掩盖问题。
- `ready` 时创建下载链接；链接与申请一对一（`uq_export_link_request`）。

## 2. 验收 1：申请人不能审批自己

三层同时挡：

1. `service.decide()` 先比较 `created_by == principal.id`，命中就返回 `403 self_approval_denied`；
   身份判断放在状态判断**之前**，这样"已通过的申请被自己再点一次"不会变成 `409` 而掩盖越权。
2. 数据库 `ck_export_no_self_approval`：`decided_by IS NULL OR decided_by <> created_by`。
   绕过服务层直接 SQL 也写不进去（`tests/test_models_constraints.py` 有用例）。
3. 拒绝事件写审计 `audit_export.approval_denied`（含 `attempted_decision`、申请人、操作者），
   事后能回答"谁试图自审、试了几次"。

拒绝事件的写法有个坑：业务异常会让事务回滚，**同一事务里的审计记录会一起消失**。
所以拒绝事件不写在业务事务里——`service.decide()` 把事件挂在 `ApiError` 上返回，
HTTP 层在事务收尾（已回滚）之后用独立事务补写（`service.flush_denial`）。
反过来，如果在外层事务还持有审计链 advisory 锁时另开连接写，会把自己锁死；
"回滚之后再写"同时解决了这两个问题。

## 3. 验收 2：范围 ≤ 31 天

- 应用层：`span = range_to - range_from > max_range_days × 24h` → `422 range_too_long`，
  详情里给出 `span_seconds` 与 `limit_seconds`，前端能直接算出超了多少。
- 数据库：`ck_export_range_span`（`range_to <= range_from + interval '31 days'`）。
  规范上限写死在约束里，`AUDIT_MAX_RANGE_DAYS` 只能调得更严，不能突破。
- 刻意**不自动截断**：截断会让申请人以为导全了，审计场景里这比报错更危险。
- 其他边界：`range_to > range_from`、`range_to` 不得晚于当前时间（容忍 60 秒时钟偏差）、
  naive 时间按业务时区解释（前端漏传时区时不静默当 UTC）。

## 4. 验收 3：15 分钟 / 3 次

**判据写在一条 UPDATE 里**，不是"先查再改"：

```sql
UPDATE audit_export_link
   SET download_count = download_count + 1, last_download_at = :now
 WHERE id = :id
   AND download_count < download_limit
   AND expires_at > :now
   AND revoked_at IS NULL
RETURNING download_count;
```

- 没有返回行 = 这次没抢到。再查一次区分 `download_link_expired` / `download_link_exhausted`（都返回 410，但 code 不同，前端可提示"重新申请"还是"已过期"）。
- 并发下"先查再改"会放过第 4 次（两个请求都读到 2）；这里 10 个并发只有 3 个成功
  （`test_concurrent_downloads_never_exceed_three`）。
- 数据库还有 `ck_link_count`（`download_count <= download_limit`）兜底，即使代码写错也不会出现第 4 次成功。

**链接本身不落库**。令牌是 `v1.<link_id>.<nonce>.<HMAC-SHA256(签名密钥, link_id|nonce)>`：

- 好处一：数据库泄露也拿不到可用链接（库里只有 nonce，密钥在环境变量里）。
- 好处二：详情页反复打开拿到的是**同一个**链接、同一个到期时刻，不存在"再点一次领取链接"就把 15 分钟重新计时。
- 好处三：想重置只能重走申请审批，天然堵住绕过次数限制的路径。
- 换 `AUDIT_LINK_SIGNING_KEY` = 全量旧链接立即失效（泄露应急手段）。

链接有效期从**生成完成**起算（`ready_at + 15min`）。生成很慢时窗口会被压缩，
这是刻意选择：宁可让人重新申请，也不给"链接长期有效"留口子。

文件读取失败（对象存储 5xx）会把这次次数还回去（`compensate_download`），
否则一次基础设施抖动就白吃一次下载机会。补扣是独立事务，因为业务事务在返回响应前已经提交。

## 5. 水印：文件名 + 每页页脚

CSV 没有"页"，但导出是给人看的：按固定行数切页（`AUDIT_PAGE_SIZE`，默认 200），
每页末尾追加一行 `#PAGE-FOOTER`，最后一列是水印：

```
申请人=张三(8e6ac736) 申请时间=2026-12-06 02:00:00+0800 导出号=EX-20261206-405abeb8 第2/4页 本页200行/共820行
```

- 页脚行第一格是固定标记，列数与正文一致，所以文件仍是合法 CSV；
  消费方过滤 `occurred_at == "#PAGE-FOOTER"` 即可（README 里给了写法）。
- 0 行导出也有 1 页页脚：空文件同样要带归属，否则等于交出一份无主文件。
- 文件名：`audit-export-<导出号>-<申请人 slug>-<申请人 id 前 6 位>-<UTC 时间>.csv`。
  中文姓名在文件名里退化成 ASCII（各系统对非 ASCII 文件名的处理不一致），
  完整中文姓名保留在页脚与 `Content-Disposition` 的 `filename*` 里。
- 时间口径：页脚用业务时区（人看），文件名用 UTC（跨时区不产生两种解读）。
- 编码 `utf-8-sig`：客户是 Windows + Excel 环境，带 BOM 双击打开中文不乱码。

## 6. 审计记录本身：只追加 + 哈希链

- 每条记录 `record_hash = sha256(prev_hash + "|" + 规范化 JSON)`，
  `prev_hash` 取同一 org 上一条的 `record_hash`；`verify_chain()` 可离线复算。
- 同一 org 的追加用 `pg_advisory_xact_lock` 串行，两个并发写入不会分叉
  （`test_concurrent_appends_do_not_fork_the_chain`：2 线程 × 5 条，链完整）。
- 数据库触发器 `audit_log_no_update` / `audit_log_no_delete` 让 `UPDATE`/`DELETE` 直接报错，
  连误操作都拦掉；清理只能 `TRUNCATE`（运维脚本走这个）。
- 记录内容不含 `updated_at` 之类会自己变的字段，只有业务事实参与哈希。

## 7. 异步生成的并发与故障

| 场景 | 处理 | 用例 |
| --- | --- | --- |
| 多 worker 抢同一任务 | `FOR UPDATE SKIP LOCKED`，4 个 worker 抢 2 个任务，不重复 | `test_only_one_worker_claims_each_job` |
| worker 崩在 running | 超过 `AUDIT_WORKER_STALE_SECONDS` 重新排队，`attempts` 递增 | `test_stale_running_job_is_requeued` |
| 重试用尽 | `retry_exhausted`，job 与申请一起 `failed`，写审计 | `test_retry_exhaustion_marks_job_failed` |
| 对象存储 5xx | `generation_error`，不建链接，写审计 | `test_storage_failure_marks_failed_and_writes_audit` |
| 行数超上限 | `row_limit_exceeded`，防止一次导出打爆内存 | `test_row_limit_fails_the_job` |
| 重复执行已完成任务 | 幂等：不产生第二个对象/链接 | `test_second_run_is_idempotent` |

行数上限（`AUDIT_MAX_EXPORT_ROWS`，默认 5 万）是为了让 CSV 能在内存里一次生成；
再大就该走分片导出，属于另一个工单。

## 8. 私有对象存储

`app/storage.py` 定义协议（`put / read / open / exists / delete`），
仓库带的 `LocalPrivateStorage` 是本地等价实现：目录 0700、按 `audit-exports/<org_id>/<request_id>/` 分前缀、
临时文件 + `os.replace` 原子落盘（多 worker 不会读到半个文件）。

**不产生任何可公开访问的 URL**：下载必须经过本服务的次数与有效期闸门，
直链 CDN 会绕过第 4 次访问限制。上线替换 S3 适配器时要求：
bucket 私有 + 禁公共读 + 服务端加密 + 生命周期 30 天删除，且**不签发预签名 GET**。

## 9. 部署注意

- API 与 worker 分开部署：生成是 CPU + IO 活，和请求处理抢进程会拖慢列表接口。
- 每个请求一个事务；下载接口把文件读取放在事务**外**（事务只包住计数与审计），
  免得一个大文件把同 org 的审计写入一起堵住。
- 审计写入在 org 维度串行（advisory 锁）。写入本身很短，但要让事务尽量短，
  这也是上面那条"读文件在事务外"的原因之一。
- 时间全部走注入时钟（`app/clock.py`），生产用 `SystemClock`（UTC），
  展示与页脚按 `AUDIT_TIMEZONE` 转换。

## 10. 已知边界

- 数据范围只做 org + site 两级，字段级脱敏不在本单。
- 导出不含"审批意见"以外的业务正文（本单导的是审计记录）。
- 未做导出文件的定时清理任务，依赖存储侧生命周期策略。
- 链接回收接口（`revoked_at`）本单只留字段与判定，未开放管理端点。
