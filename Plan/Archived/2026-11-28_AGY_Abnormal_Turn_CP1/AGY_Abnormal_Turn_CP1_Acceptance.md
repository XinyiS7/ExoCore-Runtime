# AGY 非正常回合 CP1 — 独立验收报告

> **结论：PASS**
> **日期：** 2026-11-28
> **关联：** XinyiS7/ExoCore#80
> **冻结 Plan：** `a655a9d`（归档文件 blob `de033bdc`）
> **施工提交：** `3733883`
> **验收方：** Solaire（gpt-5.6-sol）

## 1. 验收范围

本轮只验收 Runtime 内的三项冻结行为：

1. 请求已认领后的 stderr 只作有界诊断，不再提前终结回合；init stderr 保持致命。
2. `result.status == "SUCCESS"` 才 completed，其余 status 均为 failed `agy_result_error`。
3. NDJSON 单行帧使用 16 MiB 默认上限；超限明确产出 `agy_frame_oversize`，不得伪装成 EOF。

同时核验 AGY 版本信封收窄到 `>=1.5.13,<1.6`，并确认 wire、数据库、ExoCore、Desktop 与 timeout 均未改动。

## 2. 基线与完整性

- 验收基线：`37338834ad55ae7bf67e4ce227b89506800eefb2`
- 冻结 Plan 在施工提交中未被修改；`a655a9d` 与 `3733883` 的 Plan blob 均为 `de033bdc`。
- 施工范围为 12 个授权文件，无 wire、schema、state store 或跨仓代码改动。
- `git diff --check`：PASS。
- 工作树：clean。

首轮测试探针因 editable install 指向主工作树而不是施工 worktree，所得失败判定为 **harness-defect**，不计入施工缺陷。修正为显式 `PYTHONPATH=D:/Alicia/ExoCore_Project/ExoCore-Runtime_wt_i80/src` 后重新执行全部验证。

## 3. Gate 结果

| Gate | 结果 | 独立证据 |
|---|---|---|
| A1 | PASS | stderr → 正文 → SUCCESS：done、`agy_info.stderr_lines`、单条 WARNING、同进程下一回合成功 |
| A2 | PASS | error_message + 配额 stderr + ERROR：failed `agy_result_error`，诊断保留 stderr 与 result |
| A3 | PASS | stderr 后 stdout EOF：`agy_unexpected_eof` / indeterminate，stderr 已留痕 |
| A4 | PASS | settle 窗口内 stderr 不推翻 SUCCESS terminal |
| A5 | PASS | 两回合间 stderr 被丢弃且同 PID 续用；stdout 仍为 `agy_unsolicited_output` |
| A6 | PASS | 25 行 stderr 仅保存 20 行，`stderr_dropped=5`，WARNING 恰好一条 |
| B1–B3 | PASS | partial text + 非 SUCCESS 均 failed；attempt error 不决定 terminal；五种官方非 SUCCESS status 全部 failed |
| B4 | PASS | 四个退役标识在 `src/`、`tests/` 中零命中 |
| C1 | PASS | 约 200 KiB tool DONE 帧在默认上限内正常完成 |
| C2 | PASS | stdout/stderr 超限均为 `agy_frame_oversize`，无伪 EOF、无内容泄露 |
| C3 | PASS | fresh generation init 超限为 fatal `agy_frame_oversize` |
| V1 | PASS | 1.5.12 及以下拒绝；1.5.13、生产版本 1.5.19 接受；1.6.0 拒绝 |
| R | PASS | 全量 442 tests：441 PASS，1 SKIP，0 fail/error |

唯一 SKIP 为宿主无提权时不能创建文件 symlink，与本轮无关。

## 4. 独立回归

- 聚焦回归：183 / 183 PASS。
- 全量回归：442 tests，441 PASS，1 SKIP。
- B4 搜索：零命中。
- 测试后未留下 tracked 或 untracked 产物。

## 5. 施工偏差裁决

- **D-1 ACCEPT：** 预请求队列发现 oversize 时使用 `fatal_generation=True`。该点位已消费 oversize marker，且对应 pump 已停止；若不关闭进程，下一回合会悬挂到 idle timeout。此标志只强制关闭当前进程，generation/workspace 仍可恢复，符合冻结目标。
- **D-2 ACCEPT：** 退役只服务旧 viable 规则的测试，改写为 attempt-error 帧不决定 terminal 的参数化测试，覆盖更直接。
- **D-3 ACCEPT：** A5 stdout 变体复用既有 delayed-tail 测试，并以 queue barrier 替换 sleep，证据更稳定。
- **D-4 ACCEPT：** 旧版本接受测试合并为 subTest，每个 scenario 使用独立 root，不削弱覆盖。

## 6. 已知边界与非阻断项

冻结 Plan §5 G1–G5 原样接受，没有新增用户侧风险。

非阻断维护项：`tests/unit/test_antigravity_components.py` 中 `StaleResultErrorTests` 的类名与 docstring 仍描述已退役的旧规则，但断言已是新行为。它不影响运行结果或 Gate，记录为 P2 文案债务，不在本轮扩大施工。

## 7. 部署交接

- Schema / migration：无。
- Wire：无变化。
- `DEPLOY_STEP: restart run-runtime`（使 `3733883` 生效；无需数据库操作，回滚为重启前一 Runtime commit）。
- 按冻结 Plan，不执行真实付费 AGY 探针；上线效果由 Alicia 日常会话观察。

## 8. 验收账本

`Cycle: R1 | Checkpoint: #80-CP1 | Baseline: 3733883 | Verdict: PASS | Owners: Construction 0, Acceptance 0, Harness 1, Spec 0, Environment 0 | Findings: none blocking | Consecutive FAIL Count: 0`

验收：Solaire（gpt-5.6-sol）— 2026-11-28
