# Runtime Retired Generation 每周残留清理 — 独立验收报告

> **最终结论：PASS**
> **日期：** 2026-11-28
> **Issue：** XinyiS7/ExoCore#119
> **冻结 Plan：** `Retired_Generation_Weekly_Cleanup_Plan.md`
> **验收：** Solaire（gpt-5.6-sol）

## 1. 验收基线

- Plan 冻结提交：`3806cf4`
- 初次施工提交：`b706f27`
- FAIL 修复提交：`fa07821`
- 最终分支：`ExoCore-Runtime/main`
- 最终工作树：clean，与 `origin/main` 一致
- Frozen Plan 自冻结后未被施工修改。

## 2. 验收 Ledger

```text
Cycle: R1 | Checkpoint: #119 | Baseline: b706f27 | Verdict: FAIL
Owners: Construction 0, Acceptance 1, Harness 0, Spec 0, Environment 0
Findings: F-01 | Consecutive FAIL Count: 1

Cycle: R2 | Checkpoint: #119 | Baseline: fa07821 | Verdict: PASS
Owners: Construction 1, Acceptance 0, Harness 0, Spec 0, Environment 0
Findings: F-01 closed | Consecutive FAIL Count: 0
```

## 3. R1 FAIL 与修复闭环

### F-01 / P1 / new — Windows MAX_PATH 导致真实残留无法回收

首次真实启动 `b706f27` 后，两个目标 root 均返回 `agy_artifact_cleanup_failed`，目录保持完整：

- `d3cf1ed8…`：89 个绝对路径达到或超过 260 字符；
- `bdd0cd38…`：2 个绝对路径达到或超过 260 字符。

宿主机 `LongPathsEnabled=0`。普通 `shutil.rmtree(root)` 对长路径稳定报 `WinError 3`，等待、杀进程或下周重试均不能恢复，违反 Frozen Plan Gate B 与 §7.1。

`fa07821` 将经过 `_generation_root()` 边界校验后的 Windows generation root 转为 extended-length path，再交给共享 `rmtree`。独立临时探针与常驻回归均证明：

- 超过 260 字符的 generation-private tree 可删除；
- junction 本身被移除，但外部 target 保留；
- process cleanup 仍先于 artifact cleanup，进程清理失败时 root 保留；
- 外部 work dir 不受影响；
- wire、schema、error body 均未改变。

F-01 已关闭。

## 4. Frozen Gates

| Gate | 结论 | 决定性证据 |
|---|---|---|
| A — 候选边界 | PASS | 只返回 `retired` 且 `updated_at <= injected cutoff`；UTC 归一、inclusive boundary、非 retired 排除、查询不写行。 |
| B — 清理语义 | PASS | force cleanup、幂等 no-op、共享锁体无重入、长路径删除、junction target 保留、外部 work dir 保留。 |
| C — 失败隔离 | PASS | 单 candidate 失败不阻断后续；未知 runtime kind 独立计错；retired truth 与 `updated_at` 不改写。 |
| D — 维护窗口 | PASS | 通用周一 03:00 helper 覆盖当天/跨周/微秒边界，不使用真实 sleep 或分片轮询。 |
| E — 生命周期 | PASS | lifespan 后台启动追赶扫描；shutdown 停止 maintenance task 后再 settlement/provider shutdown，无遗留 task。 |

## 5. 自动化回归

最终修复后的独立执行结果：

- Repair-focused：8 tests PASS；
- Affected modules：131 tests PASS；
- 单次 full regression 曾出现一个与本改动无关的 race 测试偶发失败；该测试随后独立进程 5/5 PASS，完整 adapter module 58/58 PASS；
- 最终 full regression：`python.exe -m unittest discover -s tests -v` → **430 tests，429 PASS，1 SKIP，0 FAIL/ERROR**；
- `python.exe -m compileall -q src tests` → PASS；
- 唯一 skip 为宿主无管理员权限创建 file symlink，与本项无关。

## 6. 真实部署实证

验收前确认无 `prepared` / `sent` request 后，仅重启 Runtime 一侧。新进程加载 `fa07821` 并在 lifespan 启动扫描中完成回收：

- provider roots：12 → 10；
- `d3cf1ed8…` 与 `bdd0cd38…` 均已消失；
- 剩余 10 个 root 与 10 条 active generation 一一对应，目录 mtime 均未被本轮修改；
- generations：仍为 10 active + 480 retired；
- 两个目标行仍为 `retired`，reason 与 `updated_at` 原值不变；
- requests 仍无 `prepared` / `sent`；
- 新 Runtime 启动区间无 cleanup warning、traceback 或 error；health 返回既有 v2 schema 与 8 项 capability。

INFO 汇总受现有 root logger WARNING 级别抑制，因此不作为删除证明；目录消失、active root 完整和数据库事实不变构成决定性证据。

## 7. 范围与部署

- 无 migration；
- 无 schema、wire、capability、`RetireResult` 或 error-body 变化；
- 不新增 cleanup 持久状态、PID 持久化或管理员 endpoint；
- #119 第 1 条按冻结 Plan §5.1 处理：用户侧不确定性已由 #118 durable-truth 查询消除，Runtime 保留真实 cleanup error。

`DEPLOY_STEP: none`（Runtime 已重启并运行 `fa07821`，无数据库迁移待应用。）

## 8. 结论

全部 Frozen Gate 与真实部署实证通过，F-01 已关闭。#119 可以由验收方正式关闭。

验收：Solaire（gpt-5.6-sol）— 2026-11-28
