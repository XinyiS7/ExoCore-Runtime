# Runtime Retired Generation 每周残留清理 Plan

> **状态：FROZEN — Solaire review PASS（2026-11-28），授权按本 Plan 施工**
> **日期：** 2026-11-28
> **关联：** XinyiS7/ExoCore#119
> **施工仓：** `ExoCore-Runtime`
> **施工建议：** Ecki
> **范围纪律：** 只处理已退役 generation 的延迟清理；不修改 ExoCore continuity 状态机，不修改 HTTP/wire 契约，不引入新的持久状态。

### 修订记录（Solaire review 裁决）

| 条目 | 裁决 | 落点 |
|---|---|---|
| R1 统一维护窗口 | ACCEPT | §2.1 常量与 helper 通用化 |
| R2 weekly 主路径 / 启动扫描追赶 | ACCEPT | §2.1、§2.5（共用 `scan_once(now)`） |
| R3 artifact lock 由入口持有 | ACCEPT（必须修） | §2.3 |
| R4 只处理本进程内 session，禁止 PID 持久化 | ACCEPT | §2.3、§5 |
| R5 时间由 service 注入 | ACCEPT | §2.2、§3 |
| R7 分片轮询 | **REJECT** | 保留单次 sleep，§2.1、§5 |
| R8 测试与日志口径 | ACCEPT（口径修正） | §2.4、§4 Gate E、§7 |
| R6 #119 第 1 条 | A 与 B 均不做 | §5.1 对账 |

---

## 1. 目标

Runtime 定期回收已经确定 `retired`、且至少 7 天没有状态变化的 generation 残留：

1. 尝试关闭仍可能存活的 provider 进程；
2. 删除该 generation 的私有 provider root；
3. 单个 generation 清理失败时保留现场，等待下一轮重试；
4. `retired` 仍是不可逆的 durable truth，清理结果不得反向改写 generation 状态。

本轮采用本地个人服务所需的最小方案：**SQLite 的 retired 事实 + 残留目录存在性即构成待清理事实**，不增加 `cleanup_pending` 字段、迁移或新错误协议。

### 1.1 两条触发路径的分工

| 路径 | 触发 | 角色 |
|---|---|---|
| 维护窗口 tick | 每个维护窗口（周一 03:00 本地时间） | **主路径**：两侧服务常驻不常重启，定期回收靠它 |
| 启动扫描 | Runtime 进程 lifespan 启动后立即一次 | **追赶路径**：覆盖机器重启、代码合入、崩溃恢复 |

> 「启动扫描」指 **Runtime 进程**（`run-runtime` → uvicorn `:8766`）的 lifespan，与 Django（`run-exocore` `:8000`）无关；Django 重启不触发任何 Runtime 扫描。

两条路径共用同一个幂等扫描入口 `scan_once(now)`，触发点只决定「什么时候调一次」，禁止复制扫描逻辑。

## 2. 冻结行为

### 2.1 调度：统一维护窗口

维护窗口不是本任务的私有时间点：周一 03:00 对齐 Alessandro 的深度整理时段，**后续同类整理任务都收拢到同一窗口**。因此以通用常量与通用 helper 表达，不写成一次性描述。

```text
MAINTENANCE_WINDOW_WEEKDAY = 0      # Monday
MAINTENANCE_WINDOW_HOUR = 3         # 宿主本地时间
RETIRED_RETENTION_DAYS = 7          # 本任务私有保留期
```

- 常量与 helper `next_maintenance_window(now)` 放在 `service.py` 模块级，命名不绑定清理任务；将来第二个整理任务复用同一组常量与 helper，不另定义时间点。
- 不新增环境变量或用户配置。
- 调度语义：算出「下一个维护窗口」，单次 `asyncio.sleep` 到该时刻；**醒来后重新读取 wall clock**，若尚未到点（时钟回拨或提前唤醒）则补睡剩余时间。不使用固定 `7 * 24h` sleep（避免漂移），也不做分片/N 小时轮询。
- 起点：Runtime 启动后**先在后台执行一次扫描**（不阻塞 HTTP 服务启动），随后进入维护窗口循环。启动扫描是必要行为：本地电脑可能在周一 03:00 处于关机状态。无需保存「上次扫描时间」；重复扫描必须天然幂等。

### 2.2 候选条件

候选必须同时满足：

```text
generation.status == "retired"
generation.updated_at <= 本轮扫描开始时间(UTC) - RETIRED_RETENTION_DAYS
```

- 年龄只依据 Runtime SQLite 的 `updated_at`，禁止依据目录 mtime。
- `active`、`failed`、`starting` 三种状态**本轮一律不清理**，即使它们的残留 root 很旧。
- 未满 7 天的 retired generation 保留。
- 时间由 **service 注入**：查询方法接受调用方给出的 cutoff（UTC），**不得在查询内部读取当前时间**。`updated_at` 是 SQLite `CURRENT_TIMESTAMP` 文本（`"YYYY-MM-DD HH:MM:SS"` UTC），比较必须使用同一格式。
- 不变量（已核实）：`retire_generation` 对已 retired 的行不再更新 `updated_at`，后端重复 retire **不会**重置 7 天计时。
- StateStore 新增只读查询方法返回符合条件的 generation records；不修改 schema。

### 2.3 清理顺序

对每个候选按顺序执行：

```text
按 runtime_kind 选择 provider
  -> await provider.cleanup_retired(binding_id)
     -> 调用入口获取现有 per-binding artifact lock
     -> force 关闭残留 binding/process tree
     -> 清除该 binding 的 adapter request/proof 内存项
     -> 删除 generation private root（若存在）
```

约束：

- `cleanup_retired()` 是 `async def cleanup_retired(self, binding_id: str) -> None` 的 provider 内部维护接口，不暴露新的 HTTP endpoint。
- **锁归属（必须遵守）**：`asyncio.Lock` 不可重入。artifact lock 只由 `retire()` 与 `cleanup_retired()` 两个入口获取并持有；内部共享方法 `_cleanup_generation(binding_id, *, force)` **假设调用方已持锁**，实现中不得再次获取同一把锁（否则 `retire()` 会自锁死）。
- Antigravity 清理必须复用现有 generation-root 定位与清理代码；不得复制第二套路径规则。
- 正常 retire 仍保持现有 `force=False` 语义；延迟清理使用 `force=True`，因为 generation 已 retired 至少 7 天。
- **进程清理的能力边界**：`AgyProcessSupervisor` 的 session 表是纯内存结构，进程重启后不再认识旧 binding。因此 `force=True` 只能关闭**本 Runtime 进程内仍被 supervisor 跟踪**的残留 session；跨进程重启的孤儿进程安全由现有 Windows Job Object（`KILL_ON_JOB_CLOSE`）保证，**禁止为此引入 PID 持久化或进程扫描**。
- 外部 `EXOCORE_RUNTIME_AGY_WORK_DIR` 永不删除，清理范围只能是 Runtime 管理的 generation private root。
- root 已不存在、进程已不存在时按成功处理，保证幂等。

### 2.4 失败处理

- 每个 candidate 独立处理；一个失败不得阻止后续 candidate（包括 provider kind 未知这类查找错误）。
- 进程关闭失败沿用现有 `agy_job_cleanup_failed` / `agy_process_cleanup_failed`。
- 目录删除失败沿用 `agy_artifact_cleanup_failed`。
- 失败只写 warning 日志，至少包含 binding ID 与稳定错误码；不得打印私有目录内容。
- 失败后不改写 generation 的 `retired` 状态，不删除数据库记录，不伪报成功；残留 root 留待启动扫描或下一个维护窗口再次重试。
- 每轮结束写一条简短汇总日志：`scanned / succeeded / failed` 三个计数。
  - **口径**：`succeeded` 包含「本来就没有 root / 没有进程」的幂等 no-op，所以历史积压量大的库首次运行可能是 `scanned≈434 / succeeded≈434 / failed=0`。该计数只用于观察，**不得作为「已删除几个目录」的证据**，也不为此扩张 provider 返回结构。

### 2.5 生命周期

- `RuntimeService` 持有单个 maintenance task，禁止在同步 `__init__` 中创建 task。
- 由 FastAPI lifespan 在 event loop 已存在后启动 maintenance task（先启动追赶扫描，再进入窗口循环）。
- `shutdown()` 先停止并 await maintenance task，再进入现有 request settlement / provider shutdown 流程。
- maintenance task 停止不得改变现有 cancellation settlement 的 shield 语义。
- 单个 generation 的清理不得与 provider shutdown 交叉：task 停止在前，provider shutdown 在后。

## 3. 预计改动文件

| 文件 | 改动 |
|---|---|
| `src/exocore_runtime/state_store.py` | 增加按 `retired + 注入的 cutoff` 查询 generation records 的只读方法；不在查询内部读时钟。 |
| `src/exocore_runtime/providers/base.py` | 在 provider protocol 增加 `async def cleanup_retired(binding_id) -> None`。 |
| `src/exocore_runtime/providers/fake.py` | 增加幂等 no-op/记录式 fake 实现（记录调用；可注入失败），供单测使用。 |
| `src/exocore_runtime/providers/antigravity/adapter.py` | 抽取共享清理方法（调用方持锁）；正常 retire 使用 graceful close，延迟清理使用 force close。 |
| `src/exocore_runtime/service.py` | 维护窗口常量与 `next_maintenance_window(now)`；`scan_once(now)` 逐项失败隔离；maintenance loop 与 task 生命周期；`shutdown()` 顺序。 |
| `src/exocore_runtime/api.py` | 在 lifespan 中启动 maintenance task。 |
| `tests/unit/test_state_store.py` | **新增文件**：覆盖 cutoff 查询边界（现有 store 级测试散在 `test_v2_runtime_core.py` / `test_terminal_truth.py`）。 |
| `tests/unit/test_service.py` | 覆盖候选筛选、逐项继续、状态不改写、维护窗口 helper、task shutdown。 |
| `tests/integration/test_antigravity_adapter.py` | 覆盖 force cleanup、generation root 删除、retire 后立刻 cleanup 不死锁。 |
| `README.md` | 简述固定维护策略与「只清理 retired ≥ 7 天」的边界。 |

实际测试文件可遵循现有测试组织微调（Gate D 也可落在新建的 `test_maintenance_window.py`），但不得新建孤立测试目录。

## 4. 必须测试

### Gate A — 候选边界

- active，即使很旧，也不返回；
- `failed` / `starting`，即使很旧，也不返回；
- retired 未满 7 天，不返回；
- retired 恰好达到或超过 7 天，返回；
- cutoff 由调用方注入：测试可构造任意时间边界而不读系统时钟；
- 查询不修改 generation 行。

### Gate B — 清理语义

- stale retired generation 的残留进程被 force 关闭；
- generation private root 被删除；
- root/进程均不存在时重复执行仍成功；
- 外部 work dir 不受影响；
- 同一 binding 连续 `retire()` → `cleanup_retired()` 不挂起（artifact lock 只由入口持有，共享方法不重复取锁）。

### Gate C — 失败隔离

构造两个 stale retired candidates：第一个 provider cleanup 抛稳定错误，第二个仍被执行。断言：

- 两者数据库状态均保持 `retired`；
- 失败对象下轮仍符合候选条件；
- 汇总结果为 1 failed / 1 succeeded。

另：候选的 `runtime_kind` 在 provider mapping 中不存在时，视为该 candidate 失败并继续本轮，不得中断扫描。

### Gate D — 维护窗口调度

使用纯时间计算 helper 测试（不读系统时钟、不真实 sleep）：

- 周一 02:59 的下一次维护窗口是当天 03:00；
- 周一 03:00 或之后的下一次窗口是下周一 03:00；
- 其他日期正确落到最近的周一 03:00；
- 不以真实 sleep 等待完成测试。

### Gate E — 生命周期

- lifespan 启动 maintenance task（先追赶扫描，再进入窗口等待）；
- shutdown 能停止 sleeping task；
- 断言**可观察状态**（task 已 done/cancelled、`asyncio.all_tasks()` 不含它、`shutdown()` 正常返回），**不要**断言「没有 task warning」（取决于 GC 时机，不可靠）；
- 现有 retire、cancel、provider shutdown 测试继续通过。

## 5. 明确不做

- 不新增 `cleanup_pending`、`last_cleanup_error` 等数据库字段；
- 不新增 migration；
- 不修改 `RetireResult`、HTTP 状态码或 error body（见 §5.1）；
- 不修改 ExoCore effect matrix；
- 不为扫描增加管理员 endpoint、手动按钮或复杂配置；
- 不依据 filesystem mtime 猜测 generation 年龄；
- 不清理 `failed` / `starting` 状态的残留 root；
- 不为进程清理引入 PID 持久化、进程扫描或跨进程孤儿追踪；
- 不用分片/N 小时轮询替代「单次 sleep 到维护窗口 + 醒来重读 wall clock」；
- 不为汇总统计扩张 provider 返回结构；
- 不顺手清理 mailbox、诊断文件或外部 work dir；
- 不手工删除 conversation 95 的现有残留作为施工替代，修复上线后的启动扫描应自然回收它。

### 5.1 与 #119 期望的对账

| # | #119 期望 | 本 Plan 结论 |
|---|---|---|
| 1 | store 已确定 retired 后，provider cleanup 失败不再伪装成「retire 结果不确定」 | 用户侧不确定性已由 #118 的 durable-truth 查询消除，Runtime 保留真实 cleanup error，不再额外设计 wire 状态 |
| 2 | 清理失败可被明确记录并重试，不影响 retired 单调事实 | 覆盖：稳定错误码 + warning 日志 + 启动/维护窗口重试 |
| 3 | 启动或维护路径能回收 store 已 retired 的残留 root | 覆盖：§2.1 两条触发路径 |
| 4 | `close_binding` 失败与纯 artifact `rmtree` 失败分别定性 | 现有代码已满足（两套稳定错误码，进程失败先抛，rmtree 不执行） |

第 1 条按 Review 裁决**不新增错误码、不另立 Issue**：当前唯一真实调用方 ExoCore 已由 #118 恢复，用户侧不会卡住；现有 `agy_process_cleanup_failed` / `agy_job_cleanup_failed` / `agy_artifact_cleanup_failed` 已足够准确表达清理失败。除非以后出现新的真实使用问题，否则不另立项。

## 6. 施工顺序

1. StateStore 注入式 cutoff 查询及单测（新增 `tests/unit/test_state_store.py`）；
2. provider protocol 与 fake 实现；
3. Antigravity 共享 cleanup 抽取（调用方持锁）及 force-cleanup 集成测试；
4. 维护窗口常量与 `next_maintenance_window(now)` 纯 helper 及 Gate D；
5. `RuntimeService.scan_once(now)` 单轮扫描及失败隔离测试；
6. maintenance loop 与 task 生命周期；
7. lifespan 启停接线；
8. README 更新；
9. 跑完整 Runtime 测试；
10. commit message 使用 `refs XinyiS7/ExoCore#119`，禁止自动关闭 Issue。

## 7. 验收命令

```bash
python.exe -m unittest tests.unit.test_state_store -v
python.exe -m unittest tests.unit.test_service -v
python.exe -m unittest tests.integration.test_antigravity_adapter -v
python.exe -m unittest discover -s tests -v
```

最终验收还需确认：

- 无 wire/schema 变化；
- Runtime 启动不被首次扫描阻塞；
- 日志能区分 process cleanup 与 artifact cleanup；
- 汇总日志只含 `scanned / succeeded / failed` 计数，不据此推断删除了几个目录；
- 测试使用临时目录，不接触真实 Runtime SQLite/provider data root；
- 工作树只包含 #119 范围内改动。

### 7.1 部署时实证（一次性，不作为长期断言）

以施工当时的真实数据为基线：`providers/` 有 12 个 root / 219M，其中仅 2 个属于 retired（`d3cf1ed8…` 96M、`bdd0cd38…` 333K），其余 10 个与 10 条 active 行一一对应。上线后首次扫描应满足：

- 两个残留 root 消失，`providers/` 变为 10 个目录 / 约 122M；
- 10 个 active root 目录与内容不变；
- `runtime.sqlite3` 中这两行的 `status` / `updated_at` 不变（只删目录，不改事实）。

目录数与容量只作部署当时的实证记录，不写成常驻测试断言。

## 8. 交付物

- Runtime 实现与常驻回归测试；
- README 行为说明；
- 独立验收报告；
- PASS 后将 Plan 与验收报告归档至 `Plan/Archived/YYYY-MM-DD_Retired_Generation_Weekly_Cleanup/`，再由验收方关闭 #119（关闭评论附 §5.1 对账结论）。
