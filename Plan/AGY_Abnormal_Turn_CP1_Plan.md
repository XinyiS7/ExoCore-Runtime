# AGY 非正常回合 CP1 — stderr 不打断、result 诚实分类、帧上限 Plan

> **状态：DRAFT — 待 Solaire review**
> **日期：** 2026-11-28
> **关联：** XinyiS7/ExoCore#80
> **调查依据：** `ExoCore/Plan/design/Issue80_AGY_Abnormal_Turn_Investigation.md`（Solaire）
> **施工仓：** `ExoCore-Runtime`（单仓）
> **施工方：** 待 Alicia 指派
> **范围纪律：** 只改 Runtime 的 AGY 进程监督与 NDJSON 终局分类；不改 wire、ExoCore、Desktop、数据库，不改 idle/hard timeout。

---

## 0. 与调查报告的分歧及裁决

砚复核了 Runtime 现状，并逐条比对本机 `%LOCALAPPDATA%/ExoCore-Runtime/diagnostics/antigravity` 下全部生产诊断（10-27 至 11-28，共 66 份）。生产事实如下：

| error_code | 次数 | 事实 |
|---|---|---|
| `agy_result_error_ignored` | 55 | 10-27 → 11-19；全部 `status=ERROR, finished_reason=error` 且带正文；多数同回合无任何 error step，AGY 侧原文为 "Your **previous** response was blocked…"，即 1.5.13 前的旧 ERROR 残留 |
| `agy_idle_timeout` | 4 | 全部停在 `run_command` ACTIVE，命令本身不会返回（见 D1） |
| `agy_stderr` | 2 | 均为 `error: Individual quota reached …`，同回合已有 `error_message` |
| `agy_unknown_step_state` | 2 | 11-23，已由 `488a96d` 修复 |
| `agy_result_error` | 1 | — |
| 尾帧 / 超长帧 / usage·tool_name 形状错误 / 未知 step 带 payload | **0** | — |

另用本机 `agy changelog`（1.5.19）核对了调查中引用的版本事实。

| # | 调查报告建议 | 裁决 | 依据 |
|---|---|---|---|
| D1 | 调高 idle timeout，给 AGY 内部重试留窗口 | **移出 CP1**（Alicia 2026-11-28） | 4 次 idle 全是 agent 发出的永不返回命令：`cloudflared tunnel login`（交互登录）、`find /c /d /e …`（全盘扫描）、2× 对 tailnet 地址的 `curl` 无 `--max-time`；AGY 侧 provider_error 全空。changelog 1.5.10：限流等待上限 4 分钟，< 300s。调高只会让卡死等得更久。命令卡死由 Alicia 写入 agent 的 Gemini.md 处理 |
| D2 | 未知 step payload 隔离 + 与 `response` 对账；usage/tool_name/text_delta 形状错误降级；result 后尾帧只降 session health（四轴拆分） | **移出，且不记为待补**（Alicia 2026-11-28） | 生产零发生。它们各自已有独立错误码并会落诊断；真发生时凭实样本再单独修，不预先建设 |
| D3 | 按官方 status 全表分类（CANCELED/INTERRUPTED/WAITING/RUNNING）并读取 `finished_reason` | **收窄为二分：`SUCCESS` → completed，其余 → failed** | 生产只见过 `SUCCESS`/`ERROR`。其余状态落入 failed 已是诚实结果，且不会冒充用户 stop。`finished_reason` 原样保留在诊断 `result_record` 中，不参与逻辑。调查 §11 的裁决项 1、2、3、5 随之消失 |
| D4 | 删除"有正文 + 非 SUCCESS = completed" | **采纳，按方案 A**（Alicia 2026-11-28） | AGY 自己报 ERROR 就判 failed 并给出提示；已流出正文按 #79 照常落库，用户仍可自行 regen / 继续。changelog 1.5.13 原文："Fixed the `status` of … `stream-json` results reading `ERROR`, with the error of a failed attempt, for runs that succeeded after the CLI retried a model request; they now report `SUCCESS`."；生产为 1.5.19。因此不再设被动取证门禁 |
| D5 | `AGY_ERROR` stderr 解析为候选错误事实 | **不做** | 与调查 §10 "不为 stderr 建关键词白名单" 一致；CP1 中 stderr 只收集、不解析 |
| D6 | 明确帧上限，oversize 不伪装 EOF | **采纳** | 生产零发生，但场景真实：tool `DONE` 帧携带 `tool_info.output`（fixture `agy_1_2_5_tool_success.jsonl` 可证），`view_file` / `run_command` 大输出可轻易超过 asyncio 默认 64 KiB。改动只涉及一个参数和一个错误码 |
| D7 | CP0：补 1.5.19 受控 capture（tool 自愈、stderr notice、WAITING、partial+非 SUCCESS、finished_reason、尾帧、长静默 retry） | **取消独立 CP0** | 保留项所需的帧形状，生产诊断里已有 1.5.x 真实 ERROR result（字段：`status/response/finished_reason/usage`）；其余 capture 只服务于 D1–D3 已移出的内容。配额 stderr 无法安全诱发（见 §5 G1） |

**补充说明（回答 Alicia 的对齐问题）：** direct 路径被 safety 掐半截时，直接判 completed、不提示（`agents/services.py` 中有正文即 `break`，`finish_reason=SAFETY` 只记日志）。AGY 会在内部自动重试，CLI 没有关闭重试的参数（`agy --help` 已核实）；重试成功时，两次尝试的正文会拼在同一条消息里（生产中可见 "`*迈步往\n*索性直接…`" 这类残句）。这一差异属于 AGY 自身行为，不在本 Plan 范围内。

---

## 1. 目标

1. 回合中出现 stderr 不再立即 kill 进程，交由 AGY 的 `result`、stdout EOF 或超时来定终局。
2. AGY `result` 只要不是 `SUCCESS`，就如实判为 failed，不再用"流出过正文"把它洗成 completed。
3. 单行帧超过 asyncio 默认 64 KiB 时正常解析；超过冻结上限时，给出独立错误码。

预期效果：
- 配额耗尽：如果 AGY 打完 stderr 后给出 `result:ERROR`，这一回合会从 indeterminate（进入恢复/换代）变成确定的 failed，session 可以继续复用。
- 大输出工具帧：不再被误判为 `agy_unexpected_eof`。

---

## 2. 冻结行为

### 2.1 回合 stderr：有界收集，不终结

适用于 `process.py` 中所有"请求已认领"之后的读取点：

| 位置 | 现状 | CP1 |
|---|---|---|
| `stream_turn` 主循环（`tag == "stderr"` 分支） | `raise agy_stderr` + force close | 记录后 `continue`，继续等下一项 |
| `_assert_quiet_after_result` 的 settle 窗口 | stderr → `agy_stderr`，推翻已得 terminal | 记录后继续 settle；stdout、EOF 分支保持现状 |
| `_reject_unsolicited_output`（下一请求开始前） | 任意排队项 → `agy_unsolicited_output` 致命 | stderr 行丢弃并记 WARNING（含 binding_id，不含 request_id）；stdout 行、stdout EOF 仍按现状致命 |
| init 阶段（`_spawn` 读 init、`_assert_ready_after_init`） | `agy_init_stderr` 致命 | **不变**。模型撤回判定（`_INIT_FAILURE_CODES`）依赖它 |

"记录"指：
- 每行打一条 `_LOGGER.warning("[agy-stderr] %s", excerpt)`。内容先脱敏再截断到 `_STDERR_LOG_LIMIT`（300 字符）。脱敏沿用 `FailureDiagnostics._redact`，或与 `_log_init_stderr` 共用同一实现，不另写一套。
- 每行同时进入 `FailureDiagnostics` 新增的有界列表 `stderr_lines`：每回合最多 20 行，每行脱敏后截断到 2000 字符。超出的行只计数（`stderr_dropped`），不保存内容。
- `persist()` 输出这两个字段。
- 回合以 done 结束、但 `stderr_lines` 非空时，与现有 notes 规则一样，以 `agy_info` 落盘。

不变量：
- stderr 行与 stdout 帧一样会重置 idle 等待（沿用现有循环结构，每取到一项就重新计算 budget）。hard timeout 仍是总上限。
- stderr 内容不进入 ProviderEvent、journal，也不进入 wire。
- 不对 stderr 文本做任何关键词判定。

### 2.2 result 分类

`AgyTurnNormalizer._consume_result`：
- `status == "SUCCESS"` → `done {"finish_reason": "stop"}`（不变）。
- 其他任何字符串 status → `error {"code": "agy_result_error"}`，`terminal_status="failed"`。与本回合是否流出过正文无关。
- result 结构损坏 → 沿用现有 `agy_malformed_result` / indeterminate。

删除：
- `latest_answer_attempt_viable`、`ignored_result_error` 字段及其注释；
- `stream_turn` 中的 `agy_result_error_ignored` 诊断分支；
- `_STALE_ERROR_LOG_LIMIT`，以及只为该规则存在的日志。

保留：`_fail_answer_attempt` 的 note、日志和 `answer_chars`，它们用于事后看清重试是续写还是重写。

不新增：不读取 `finished_reason` 参与逻辑，原始 result 帧已经在诊断的 `result_record` 中。

下游（只核对，不改）：failed + 已流出正文，由 ExoCore #79 finalizer 落库并显示错误提示，这条路径生产里已经走过（`agy_result_error` 1 次）。wire 错误码不新增。

### 2.3 单行帧上限

- `AgyProcessConfig` 新增 `max_frame_bytes: int = 16 * 1024 * 1024`。不新增环境变量；做成配置字段只是为了让测试能注入小值。
- `_spawn` 调 `asyncio.create_subprocess_exec(..., limit=self.config.max_frame_bytes)`，stdout 和 stderr 同受此限。
- `_pump`：`readline()` 因超限抛 `ValueError`（含 `LimitOverrunError` 路径）时，先入队一个与 EOF 区分开的 oversize 标记，再结束读取。不得只走 `finally` 入队 `None`。
- 所有出队消费点遇到 oversize 标记：
  - 回合内、settle 窗口、下一请求开始前 → `ProviderAdapterError("agy_frame_oversize", terminal_status="indeterminate")`，沿用现有 force close 路径；
  - init 阶段 → `ProviderAdapterError("agy_frame_oversize", fatal_generation=True)`。
- `FailureDiagnostics.observe` 对 oversize 只记 `{"channel": ..., "oversize": true}`，不保存内容。
- 标记的具体表示（sentinel 对象或独立 tag）由施工方决定，但必须满足：类型检查与现有 `line is None` 的 EOF 判断不会相互误判。

### 2.4 文档同步

- Runtime `AGENTS.md`：#78 那条（"EOF, stderr and timeouts remain transport `indeterminate`"）改为：turn stderr 只是诊断、不决定终局；非 `SUCCESS` 的 result 一律 failed；补上帧上限与 `agy_frame_oversize`。
- `ExoCore/Plan/ExoCore_update_log.md`：追加一条 #80 CP1 记录。

---

## 3. 不改动

- wire / `contracts.py` / HTTP API / SQLite schema；ExoCore 与 Desktop 任何文件。
- `idle_timeout_seconds` / `hard_timeout_seconds` / `--print-timeout` 取值（D1）。
- init 阶段 stderr 行为；result 后的 stdout 尾帧、EOF、重复 result 处理（D2）。
- 未知 step、字段形状错误的现有 fail-closed 行为（D2）。
- `agent_response/ERROR`、`tool/ERROR`、`error_message` 的现有 note 行为。

---

## 4. 验收 Gate

测试优先放在现有文件中：`tests/unit/test_ndjson_attempt_errors.py`、`tests/unit/test_antigravity_components.py`、`tests/integration/test_v2_antigravity_runtime.py`、`tests/integration/test_antigravity_adapter.py`、`tests/unit/test_failure_diagnostics.py`。需要的 fake 场景加到 `tests/fixtures/fake_agy.py`。

| Gate | 场景 | 期望 |
|---|---|---|
| A1 | 回合中 stderr 一行 → 正文 → `result:SUCCESS` | done；stderr 行进入 `agy_info` 诊断（已脱敏）；进程未被 kill；同一 binding 的下一回合在**同一进程**上成功 |
| A2 | `error_message` step → stderr 配额文案 → `result:ERROR` | failed `agy_result_error`；诊断含 stderr 行与 result_record |
| A3 | stderr → stdout EOF | `agy_unexpected_eof` / indeterminate（固定 §5 G1 的现状） |
| A4 | `result:SUCCESS` 后 settle 窗口内出现 stderr | 终局仍为 done |
| A5 | 两回合之间排队一行 stderr | 下一回合正常执行；改为排队一行 stdout 时仍为 `agy_unsolicited_output` |
| A6 | 超过 21 行 stderr | 诊断 `stderr_lines` 正好 20 行，`stderr_dropped` ≥ 1 |
| B1 | 正文 content_delta → `result:ERROR`（回合内无任何 error step；现有 "stale error → done" 测试改写为本条） | 先产出 content_delta 事件，终局为 failed `agy_result_error`；不出现 `agy_result_error_ignored` |
| B2 | `agent_response/ERROR` → 重试正文 → `result:SUCCESS` | done（现有用例保持绿） |
| B3 | `result.status` 为 `CANCELED` / `INTERRUPTED` / `WAITING` 且带正文 | failed `agy_result_error` |
| C1 | 单行 tool `DONE` 帧约 200 KiB（`tool_info.output` 大字段），默认上限 | 正常解析为 lifecycle，回合 done |
| C2 | 注入 `max_frame_bytes` 小值，stdout 发超限行 | `agy_frame_oversize` / indeterminate；**不是** `agy_unexpected_eof`；诊断记 oversize 且无内容 |
| C3 | init 帧超限 | `agy_frame_oversize`，generation 致命 |
| R | 全量回归 | `python.exe -m unittest discover -s tests -v` 全绿；init stderr 现有用例（模型撤回、resume 包装、脱敏）不改仍绿；`git diff --check` 干净 |

不做真实 AGY 探针。实际效果由 Alicia 在日常会话中观察，Builder 只负责代码层面的验证。

---

## 5. 已知缺口（如实标注，不在 CP1 解决）

- **G1 配额 stderr 后 AGY 不给 result 而直接退出。** 这种情况下仍判 `agy_unexpected_eof` / indeterminate，A2 的收益不成立。配额无法安全诱发，所以无法在验收中证明 AGY 1.5.19 一定会补 `result:ERROR`。changelog 1.5.10 写的是 "weekly quota errors now stop the turn right away"，只是间接证据。即便如此，诊断里也会留下 stderr 原文，供下次定位。
- **G2 AGY 打出 stderr 后既不出帧也不退出。** 原来会立即 kill，现在最长要等 idle timeout（300 秒）。生产中没有出现过这种形态，接受。
- **G3 AGY 内部重试时，两次尝试的正文拼接。** 属于 AGY 行为，Runtime 无法区分"续写"还是"重写"，不处理。
- **G4 部署后观察。** 如果 1.5.19 在某种重试路径上仍残留旧 ERROR，界面会对实际完整的回复显示失败提示，诊断会以 `agy_result_error` 落盘（含 notes 与 result_record）。出现后凭样本再议，不预先保留兼容分支。

---

## 6. 施工纪律

- 只在 `ExoCore-Runtime` 仓内改动，建议使用独立分支或 worktree；commit 写 `refs XinyiS7/ExoCore#80`，禁止使用 `fixes` / `closes`。
- 运行中的 Runtime 不会自动重载，施工期间不影响生产；合入后需要 Alicia 重启 `run-runtime` 才生效。
- 预计改动文件：`providers/antigravity/process.py`、`providers/antigravity/ndjson.py`、`providers/antigravity/diagnostics.py`、`AGENTS.md`，加上述测试文件与 `fake_agy.py`。

起草：砚（claude-opus-5-5）— 2026-11-28
