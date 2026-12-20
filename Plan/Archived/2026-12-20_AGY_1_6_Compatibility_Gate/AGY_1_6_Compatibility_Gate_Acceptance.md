# AGY 1.6 Compatibility Gate — 独立验收报告

- **结论：** PASS
- **日期：** 2026-12-20
- **关联：** XinyiS7/ExoCore#178
- **冻结 Plan：** `f1f2ce8`
- **实现提交：** `ce789f6`
- **部署合并：** `dbc9c5b`
- **验收方：** Solaire（gpt-5.6-sol）

## 1. 验收边界

本次验收覆盖 ExoCore-Runtime 对 AGY CLI `1.6.x` 的兼容放行，以及 generation-private 登录发现 marker：

- 支持信封由 `>=1.5.13,<1.6` 调整为 `>=1.5.13,<1.7`；
- 每个 generation 隔离 profile 内由 Runtime 创建并验证 `.gemini/antigravity-unified-session`；
- marker 必须为普通、非 reparse、0 字节文件；
- 不读取或复制真实 HOME、账号、Token 或 OAuth 凭据；
- HOME、USERPROFILE、AppData、XDG 与 TEMP 继续保持 generation 隔离；
- NDJSON、hook receipt、工具终态及 Runtime wire 契约不放宽。

## 2. 静态与自动化门禁

| Gate | 结果 | 证据 |
|---|---|---|
| 实现与冻结 Plan 一致 | PASS | 版本门禁、marker restore/verify、错误映射、fake AGY、README/AGENTS 均完成源码核对 |
| 聚焦回归 | PASS | 施工方相关模块 162 项通过，现有 fixture replay 未修改 |
| Runtime 全量回归 | PASS | 466 项：465 PASS，1 SKIP，0 FAIL/ERROR；跳过项仅为主机无提权文件 symlink 能力 |
| 变异验证 | PASS | 版本上限收窄/放宽、移除 marker 创建、写入非空 payload 均使对应测试转红 |
| 编译与差异检查 | PASS | `python.exe -m compileall -q src`、`git diff --check` |
| 数据与协议 | PASS | 无 schema、数据库、wire 或 capability 变更 |

### 验收 Harness 校正

首次从临时 worktree 运行全量测试时，Python editable install 错误导入了主目录旧版 `src`，造成 3 FAIL / 2 ERROR。确认 import path 后，以 worktree `src` 显式设置 `PYTHONPATH` 重跑，466 项全绿。该结果属于验收环境缺陷，不是施工缺陷；部署后主目录 import path 已确认指向 `dbc9c5b`。

## 3. Gate 0：零回合生产解析

施工方使用生产 `AgyProcessConfig.official()` 与隔离环境完成零回合核验：

- `agy --version`：`1.6.1`；
- `models`：23 个 slug 全部通过生产 `_parse_models`；
- `/quota`：通过生产 `_parse_quota`，保持零回合；
- marker 在命令前后均为普通、非 reparse、0 字节文件；
- HOME、USERPROFILE、AppData 与 TEMP 均位于 generation profile；
- 未读取或复制真实 HOME 文件及凭据。

## 4. 部署后 R1–R5 真机矩阵

### R1 — Carbon 新 generation 首轮：PASS

- generation：`31f59cbe-3c0b-4e54-8994-9306571643ed`；
- request：`9662ad95-134c-49c0-81c1-e5ed60894ce8`；
- requested `gemini-4-carbon`，effective `gemini-4-carbon-medium`；
- 终态 `done / completed`，无 `agy_*`、unknown、malformed 或 receipt 错误；
- terminal certification 必经 mailbox receipt 校验，成功终态证明 receipt 有效；
- R1 后 marker：普通、非 reparse、0 字节。

### R2 — 同 generation resume：PASS

- request：`62577f31-8f01-48bf-8520-156f6720ee66`；
- 未创建新 generation，复用同一 `provider_session_id`，走 `--conversation` 续接；
- 终态 `done / completed`，无兼容或 receipt 错误；
- R2 后 marker 仍为普通、非 reparse、0 字节，AGY 未在真实回合中改写 marker。

### R3 — Helium：PASS

- request：`5d12a698-52b6-4e76-9114-6176ffe9603d`；
- requested `gemini-helium`，effective `gemini-helium-high`；
- 终态 `done / completed`；
- 无认证、quota、unknown、malformed 或 receipt 错误。

### R4 — 工具成功终态：PASS

- request：`ee49f7be-8f6e-4077-9faf-5fafd00191b0`；
- `personal_skill(action="validate", skill_name="issue178-probe")` 实际执行；
- lifecycle：`ACTIVE → DONE`；
- outcome：`tool_completed`；
- 回合终态 `done / completed`。

### R5 — 工具失败终态：PASS

- request：`82b1a09b-1711-4083-beaa-76be9a3e56dc`；
- `read_file` 读取不存在文件，实际产生工具失败；
- lifecycle：`ACTIVE → ERROR`；
- outcome：`tool_error`；
- 整体回合仍为 `done / completed`，符合冻结契约。

## 5. 部署状态

- Runtime `main`：`dbc9c5b`；
- `origin/main`：与本地同步，0 ahead / 0 behind；
- `run-runtime` 已重启并完成启动；
- `:8766/v2/health`：`status=ok`；
- 工作树干净；
- **DEPLOY_STEP：none**；
- 不需要数据库迁移或状态重置。

## 6. 最终结论

#178 的版本信封、登录发现 marker、隔离边界、Carbon/Helium、首轮/续接、hook receipt，以及工具成功/失败终态均通过独立验收。未发现阻断缺陷或静默降级。

**最终结论：PASS。可以关闭 Issue #178。**
