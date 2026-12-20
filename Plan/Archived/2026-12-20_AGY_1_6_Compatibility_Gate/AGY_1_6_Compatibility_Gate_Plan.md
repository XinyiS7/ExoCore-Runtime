# AGY 1.6.x 兼容门禁放宽

> Issue：XinyiS7/ExoCore#178（P1 · area:runtime · bug）
> 状态：Reviewed / Frozen — 待 Alicia 施工授权（Revision 2：Gate 0 发现 1.6.x 登录发现变化后扩展，D3）
> 分支 / worktree：`issue178-agy-1-6` / `ExoCore-Runtime-wt-issue178`（基线 `e152134`）
> 范围：只改 ExoCore-Runtime。不改 ExoCore / Desktop，不改 wire 契约，也不改 `RUNTIME_CAPABILITIES`。

## 1. 目标

本机官方 AGY 已经自动升级到 1.6.1，而 Runtime 的 preflight 兼容信封仍是 `>=1.5.13,<1.6`。因此每个 Subscription Runtime 回合都会在 `--version` 这一步以 `agy_version_unsupported` fail closed，`models`、`/quota`、进程 spawn 和用户 stdin 都走不到。

本单先用零回合事实加 changelog 核对确认 1.6.x 没有动到 Runtime 依赖的那部分契约，再把信封放宽到 `>=1.5.13,<1.7`。1.7.0 起继续 fail closed，下限 1.5.13（#80 的重试终态下限）不变。

Gate 0 另外查出一处 changelog 没写的变化：1.6.x 判断是否已登录，要看 `USERPROFILE` 下的 `.gemini/antigravity-unified-session`。Runtime 把 `USERPROFILE` 指向 generation profile，所以每个 generation 都会被判为未登录。本单因此加一项最小适配（D3）：Runtime 在每个 generation profile 里自己创建这个 0 字节标记文件。

## 2. 已核实的零回合事实（2026-12-20，砚，本机用户 profile，未产生模型回合）

方法：直接调用 `agy.exe`，输出按 Runtime 生产解析规则检查，只记录形状，不记录账户内容。

| 项 | 结果 | 对应的 Runtime 解析 |
|---|---|---|
| `agy --version` | exit 0，stdout `1.6.1`，stderr 为空 | `_VERSION_PATTERN` 可匹配；目前被 `<1.6` 拒绝，这就是故障点 |
| `agy models` | exit 0，stderr 29 字节（进度行，`allow_stderr=True`）；23 个 slug，全部满足 `[a-z0-9][a-z0-9.-]*` | `_parse_models` 可通过。清单里有 `gemini-4-carbon-{low,medium,high}`、`gemini-helium-{low,medium,high,xhigh}`，与 ExoCore `engines/agy_execution_map.py`（2026-12-20 条目）一致 |
| `agy -p /quota --output-format json` | exit 0，stderr 为空；顶层键为 `command, conversation_id, duration_seconds, num_turns, response, status, usage`；`status=SUCCESS`，`num_turns=0`；`usage` 五个计数全为 0；`command.data.groups` 为 2 项 list | `_parse_quota` 的取键路径和零回合哨兵成立 |
| `agy --help` | Runtime argv 用到的 `--agent / --model / --input-format / --output-format / --print-timeout / --dangerously-skip-permissions / --sandbox / --conversation` 全部仍在 | argv 不需要改 |

在隔离 generation profile 下的结果见 §2.1。

### 2.1 Gate 0 诊断（2026-12-20，砚，零回合，已完成）

方法：环境与生产一致，`AgyProcessConfig.official()` 加 `_isolated_environment(profile)`，只把 profile 根换成一次性临时目录。不复制凭据，不读任何文件内容。

| 步 | 结果 |
|---|---|
| 空临时 profile | `--version` 为 1.6.1。`models` 报 `agy_models_unavailable`，stderr 原文为 "Please sign in to view available models"。`/quota` 报 `agy_auth_unavailable`。`login --status` 显示 not signed in |
| 官方入口 | `agy login --help` 只有 `--no-browser` / `--status`。全局 help 和 changelog 都没有选择 account、profile 或配置目录的入口。唯一相关的环境变量 `AGY_ADC_AUTH` 属于 Runtime 禁用的 ADC |
| 单变量恢复 | 其余变量保持隔离，只把一个变量恢复为真实值：恢复 `HOME`，仍未登录；恢复 `USERPROFILE`，已登录。恢复 `APPDATA`、`LOCALAPPDATA`、`XDG_*`、`TEMP` 均无效 |
| 候选定位 | 只列了真实 `~/.gemini` 的名称、类型和大小，没有读内容 |
| 复制二分 | 第一组只把 `~/.gemini/antigravity-unified-session`（普通文件，0 字节）用 copyfile 复制进临时 profile 的 `.gemini/`，没有用 symlink 或 junction。结果：`login --status` 返回 0；同一环境下 `models` 通过 `_parse_models`（23 个 slug），`/quota` 通过 `_parse_quota` |
| 真实源 | 该文件仍是 0 字节，mtime 仍为 2026-12-15，诊断过程没有写回它 |

结论：
- 登录发现只依赖这一个空标记。
- OAuth 凭据本身在 Windows 凭据管理器（`gemini:antigravity-unified`），不在 profile 里，也不需要整个 HOME。
- 1.5.x 在同样的隔离下能登录，所以这是 1.6.x 新增的要求。本机没有旧版二进制可以对照，这一点是推断。

## 3. changelog 交叉核对（`agy changelog` 离线权威，1.5.20–1.6.1）

1.5.20–1.5.32 本来就在现有信封内，AGY 在同一 minor 内自动更新时不会被门禁拦下，所以本单的增量是 1.6.0 和 1.6.1。1.5.20–1.5.32 中涉及 headless、result、resume、quota 的条目（例如 1.5.x 修复的 print 模式 `result.error` 覆盖、未知 `--conversation` 改为非零退出）也已过目，都不改变 Runtime 依赖的结构。下表只列与 Runtime 调用链有交集的条目，其余（Agent View、`agy server`、`--hub`、Remote Control、主题、语音、swarm 等）不在调用链上。

| 版本 | 条目 | 对 Runtime 的影响 | 处理 |
|---|---|---|---|
| 1.6.0 | hook 初次发现移出同步启动路径，且只扫描已启用插件的 hook manifest | Runtime 往 generation profile 的 `.gemini/config/hooks.json` 写入 `PreInvocation` ephemeral hook。若新版本不再发现这个位置，或首轮 hook 的发现晚于调用，ephemeral 就会丢 | 不预先改代码。终态认证要求 mailbox receipt 存在（`ephemeral_receipt_missing` 会 fail closed，且为 `fatal_generation`）。有效 receipt 证明 hook 被发现、执行并消费了 mailbox；它不能单独证明 AGY 把注入内容送进了模型。R1 判定的只是"发现 / 执行时序"这一风险 |
| 1.6.0 | headless（`-p` / `--input-format stream-json`）会话默认不出现在 Remote Control 列表与搜索里 | 无，Runtime 不读这些列表 | 无 |
| 1.6.0 | MCP 拒绝含路径分隔符、遍历段或控制字符的 server / tool 名；从 MCP 响应里剥掉保留的 compaction 元数据键 | server 名 `exocore-memory`，工具名由 ExoCore manifest 提供（snake_case），都不触发 | 由 R3 / R4 确认 |
| 1.6.0 | MCP 工具按名称确定性排序 | 只影响模型可见的工具顺序，有利于 prompt cache | 无 |
| 1.6.0 | subagent 默认非交互 | Runtime 不依赖 subagent 的交互工具 | 无 |
| 1.6.1 | `read_file` 默认不再带 `<line>:` 行号前缀，stream-json 里的 tool 输出也一样 | 只影响模型可见的工具输出文本，不影响 NDJSON 结构，Runtime 不解析其内容 | 无 |
| 1.6.1 | `--version` 改在 flag 解析之后执行；`--version` 前有未知 flag 时 exit 2 | Runtime 只调用 `<agy> --version`，不受影响 | 无 |
| 1.6.1 | print 模式取消或流错误后不再留下后台、守护任务，也不再占住父进程管道 | 对 CP4 stop / hard-cancel 是正向修复 | 无 |
| 1.6.1 | headless 模式（print、`agy models`）启动时不再打开 `/dev/tty`、不再拉起 `tmux` | 正向 | 无 |
| 1.6.1 | 支持 Agent Plugins 1.1.0 的 `hooks.json`（`SessionStart / PreToolUse / PostToolUse / Stop / UserPromptSubmit`） | 只对插件生效。外置 work_dir 下的 `.agents/plugins` 在 spawn 前已被拒绝（AGENTS.md），generation profile 也不装插件；本机 `D:/Alicia/.agents` 不存在 | 无 |

结论：changelog 中没有 NDJSON 事件或 step 结构、`result` 终态、`models` 或 `/quota` 输出、argv 的变更条目。若有未写进 changelog 的漂移，`ndjson.py` 现有契约分两类处理：

- 回合以 `indeterminate` 终止：未知 event（`agy_unknown_event`）；结构畸形（`agy_malformed_*`）；未建模的 step type 携带正文、工具数据或 usage（`agy_unknown_step`）。
- 只记入有界诊断（`unrecognized_steps`），回合继续：已建模 step type 出现未建模的 state；未建模 step type 不带可消费 body。

所以第二类漂移不会让回合失败。工具契约只能由 R4 / R5 实际观察到目标工具状态来判定，result `SUCCESS` 不能代替（见 §4.3）。

## 4. 范围

### 4.1 必做

1. `process.py` `_preflight`：上限 `(major, minor) >= (1, 6)` 改为 `>= (1, 7)`。改写门禁注释：1.6.x 依据本单零回合事实、changelog 核对和真机矩阵放行；下一 minor（1.7.x）仍拒绝。
2. `ndjson.py` 模块 docstring 的信封改为 `<1.7`。
3. `tests/fixtures/fake_agy.py`：
   - 新增 `version_1_6_1` 场景。在这个场景下，若 `$USERPROFILE/.gemini/antigravity-unified-session` 不存在，`models` 按真机行为退出 1，stderr 为 sign-in 提示（`/quota` 同理），用来复现未登录；
   - `bad_version` 改为 `1.7.0`，注释里的 "1.5.x -> 1.6.0" 同步改掉。
4. `tests/integration/test_antigravity_adapter.py`：
   - 接受用例改名并加入 `version_1_6_1`（与 1.5.13、1.5.19 并列）。走完整生产路径：prepare 创建标记后，version / models / quota preflight 通过，回合 `done`；
   - `startup_faults` 中 `bad_version` 的注释改为 1.7.0；
   - 下限拒绝用例不动；
   - 新增登录标记用例（见 §6.2）。
5. `README.md`、`AGENTS.md`：
   - 信封改为 `>=1.5.13,<1.7`，证据口径加一句"1.6.x 依据 #178 的零回合事实与真机矩阵放行"；
   - 记录 1.6.x 的登录标记要求和它的安全边界（见第 6 项）。
6. **登录标记（D3）**：`adapter.py` 中现有的 profile security artifact 接缝。
   - **创建**：在 `_restore_security_artifacts` 里用现有的 `_atomic_write_bytes(path, b"")` 写 `profile/.gemini/antigravity-unified-session`。它先在同目录写临时文件，再用 `os.replace` 替换。
     - 与同处的 `hooks.json` 一样每次都重写，所以下面三种情况都会自愈成 Runtime 拥有的普通 0 字节文件：标记缺失、标记是非空普通文件、标记文件本身是 symlink。替换只作用在链接本身，不跟随链接读写真实目标；
     - 已有 generation 在下一次 prepare 时会补上标记；
     - `profile/.gemini` 等受控父目录沿用现有的 reparse fail-closed；
     - 标记路径是目录，或原子替换失败时，捕获 `OSError` 并统一映射为 `agy_security_artifact_invalid`，不能把原始 `OSError` 漏出去。
   - **校验**：`_verify_security_artifacts` 只检查最终状态：存在、是普通文件、不是 reparse、大小为 0，否则 `agy_security_artifact_invalid`。
     - 链接检查沿用现有的 `controlled_paths`，不另建平行校验；
     - 调用链：首次建立 generation，以及每轮 `prepare_turn` → `_load_layout`，都是先 restore 再 verify。
   - **删除**：retire 删除整个 generation root，标记随之删除，不需要额外处理。
   - **版本**：对所有当前支持的版本一律创建，不加 1.5 / 1.6 分支。
   - **安全边界**：
     - Runtime 从不读取或复制真实 HOME 下的任何文件，标记是 Runtime 自己新建的空文件；
     - 不复制账号、token 或凭据，OAuth 仍由 Windows 凭据管理器持有，标记只是 1.6.x 的登录发现开关；
     - `HOME`、`USERPROFILE`、`AppData`、`XDG_*`、`TEMP` 全部继续指向 generation profile，`_isolated_environment` 不改动。
   - 不在 preflight 里临时复制用户文件。

### 4.2 不做

- 不改 argv、NDJSON 解析、result 投影、timeout、权限策略、hook 或 MCP 配置的写法。
- 不接入 1.6.x 新增的 `agy server`、`--hub`、Agent View、`agy acp`、Agent Plugins 1.1.0。
- 不加版本分支（例如"1.6 走 A、1.5 走 B"）。
- 不改 #80 的错误可见性。前端的通用失败文案仍归 #80。
- 不新增 fixture capture（D1，Alicia 已裁定）。

### 4.3 停手条件（施工中或真机走查中，只要命中任意一条就停下，向 Solaire 和 Alicia 报告，不顺手适配）

- Gate 0 或真机矩阵出现 `agy_models_unavailable`、`agy_auth_unavailable`、`agy_quota_not_zero_turn`、`agy_unknown_event`、`agy_unknown_step`、`agy_malformed_*`、`ephemeral_receipt_*`；
- R4 / R5 预期的工具终态（`tool_completed` / `tool_error`）没有出现，只留下未知或被记入诊断的状态。这种情况即使 result 是 `SUCCESS` 也停，不当作工具契约通过；
- 任何需要改 ExoCore ↔ Runtime wire 或 ExoCore 侧代码才能恢复的情况；
- 需要改 argv 或 hook / MCP 配置格式；
- 登录标记方面，出现以下任一情况就停，不再继续适配：标记必须带内容；需要真实 HOME 或凭据；AGY 删除、改写标记或往里写入内容（由施工后的 Gate 0 第二段和 §6.3 的标记不变门禁检查）。

## 5. 关键文件

| 文件 | 变更 |
|---|---|
| `src/exocore_runtime/providers/antigravity/process.py` | 上限改为 `(1, 7)` 和门禁注释 |
| `src/exocore_runtime/providers/antigravity/ndjson.py` | 模块 docstring |
| `src/exocore_runtime/providers/antigravity/adapter.py` | `_restore_security_artifacts` 创建登录标记；`_verify_security_artifacts` 校验它 |
| `tests/fixtures/fake_agy.py` | `version_1_6_1`，标记缺失时表现为未登录；`bad_version` 改为 1.7.0 |
| `tests/integration/test_antigravity_adapter.py` | 接受用例加入 1.6.1；`bad_version` 注释；登录标记用例 |
| `README.md`、`AGENTS.md` | 信封口径；登录标记要求与安全边界 |

无 schema、数据库或 migration 变更，也没有 ExoCore 侧改动。

## 6. 验证

### 6.1 Gate 0：隔离 profile 零回合（砚）

分两段，环境都与生产一致：`AgyProcessConfig.official()` 及其 `environment_overrides`，调用 `_isolated_environment(profile)`，只替换 profile 根，不复制登录凭据。脚本放在 `.agent/tmp/issue178/`，不提交，跑完连同临时 profile 一起删除。全程不产生模型回合。

1. **诊断（已完成）**：见 §2.1。空 profile 未登录；只复制空标记就恢复了 `login --status`、`models` 和 `/quota`。
2. **施工后验证**：
   - 用一次性 generation root 调用生产 `_restore_security_artifacts` 生成 profile（标记由生产代码创建，不从真实 HOME 复制）；
   - 再跑 `--version`、`models`、`-p /quota --output-format json`，stdout 交给生产的 `_parse_models` / `_parse_quota`；
   - 只记录 exit code、slug 数量、是否通过解析，以及运行后标记是否仍为普通 0 字节文件。

### 6.2 施工方聚焦验证（砚）

- 版本门禁相关用例：低于下限拒绝；1.5.13、1.5.19、1.6.1 接受；1.7.0 在用户 stdin 之前拒绝（`startup_faults`）。
- 登录标记：
  1. 认证语义：直接调用 fake `version_1_6_1`，使用临时 `USERPROFILE`。没有标记时，`models` 和 `/quota` 表现为未登录；放入空标记后，两者都能通过生产解析器；
  2. 完整 adapter 路径：prepare 创建标记，1.6.1 的 preflight 通过；
  3. 在下一次 prepare 之前删除标记，或把它写成非空普通文件，下一次 prepare 都会自愈，最终是普通文件、大小为 0；
  4. 在标记位置放一个普通目录，prepare 以受控的 `agy_security_artifact_invalid` 失败。Windows 上必跑，不依赖 symlink 权限；
  5. 隔离环境：沿用 fake spawn evidence 记录的 `home` / `userprofile`，断言它们是 generation profile，而不是真实 HOME。
  - 不做以下两类测试：
    - 让完整 adapter 绕过 restore / verify、在缺标记的状态下一路走到 `models` 才失败：真实路径不存在这种状态；
    - 专门针对标记文件 symlink / junction 的测试：父目录已有 reparse 守卫，文件 symlink 会被原子替换自愈。
- 既有 fixture replay：`tests/unit/test_ndjson*` 和 adapter 中的 fixture 回放用例原样跑，不改动。
- 变异检查各一次，脚本按次数断言、精确替换一处：
  1. 上限退回 `(1, 6)` → 1.6.1 接受用例转红；
  2. 上限放到 `(1, 8)` → `bad_version`（1.7.0）用例转红；
  3. 去掉 `_restore_security_artifacts` 中创建标记的那一行 → 完整 adapter 和 prepare 用例转红；
  4. 把标记写入内容从 `b""` 改成 `b"x"` → 最终大小为 0 的断言转红。

  不拿"去掉 verify 的大小检查"做变异：restore 之后紧接 verify，单独出现非空标记再进 verify 的状态在真实路径里不会发生。
- `git diff --check`。
- Runtime 全量回归由验收方按 diff 判断是否需要、如何跑，施工方不代跑。

### 6.3 真机矩阵（Alicia 走查，砚不跑付费回合）

前提：代码验收 PASS，合入 Runtime main，并重启 `run-runtime`（顺序见 D2）。Alicia 在她指定的测试会话里依次发消息；砚只在事后读 Runtime 日志和 ExoCore 的 RuntimeTurn 记录，核对终态与错误码。

| # | 动作 | 判定 |
|---|---|---|
| R1 | Carbon（`gemini-4-carbon-*`）新会话第一条文本消息，即新 generation 首轮 | `done`；preflight 完整通过；mailbox receipt 有效（硬门禁，覆盖 1.6.0 的 hook 发现 / 执行时序）。Alicia 看到的回复只作辅助观察 |
| R2 | 同一会话第二条消息 | 走 `--conversation` 续接，`done` |
| R3 | Helium（`gemini-helium-*`）一条文本消息 | `done` |
| R4 | 让 agent 调用 `personal_skill(action="validate", ...)`（#173 冒烟） | 观察到该工具 `DONE`（投影为 `tool_completed`），回合 `done` |
| R5 | 让 agent 读取一个不存在的文件，制造工具失败 | 观察到该工具 `ERROR`（投影为 `tool_error`），回合仍 `done` |

**标记不变门禁**：
- 什么时候查：R1 完成后、R2 开始前，以及 R2 完成后，砚各查一次该 generation profile 里的标记，必须仍是普通文件、大小为 0。只看元数据，不读内容（大小本来就是 0）。
- 为什么要在这两个时间点查：下一次 prepare 会把标记自愈，所以必须赶在自愈之前查，才能抓到"零回合不写、真实回合却往标记里写会话内容"这一情况。
- 查出问题怎么办：若发现标记被 AGY 删除、改写或写入内容，命中 §4.3 停手条件。

R4 / R5 只有实际观察到目标工具调用才算完成这一关。如果模型没有调用工具，这一轮不判 PASS 也不判 FAIL：换更明确的指令重发。两项选的都是只读、无副作用的动作。

AGY 内部 retry 无法在受控条件下诱发，所以不单列。若走查期间出现 retry，按 #80 的契约核对终态：result 为 `SUCCESS` 判 `done`，其余判失败。

## 7. 部署、回滚与 #173 衔接

- **部署**（ExoCore 不需要动作）：
  1. 确认 Runtime 没有 active turn；
  2. merge 到 Runtime main 并 push；
  3. 重启 `run-runtime`；
  4. 确认 `:8766/v2/health` 正常；
  5. 再开始 R1–R5。
- **preflight 缓存**：preflight 成功后按进程缓存，失败时不缓存。走查期间如果改了 profile、auth 或 AGY 环境，必须先重启 `run-runtime` 再判定。
- **故障期失败过的会话**：它们因 `fatal_generation` 被关闭的是 AGY 进程，不是会话。预期下一条消息会重新 preflight 并正常执行。如果走查发现某个会话需要手动处理才能恢复，就记录现象并停下，不在本单修。
- **回滚**：
  1. 等 active turn 进入终态；
  2. 精确 `git revert` 本单的实现提交（门禁和登录标记）；
  3. 重启 `run-runtime`；
  4. 确认已回到 1.6 fail-closed（`agy_version_unsupported`）。

  回滚只恢复代码，不做状态重置。已经创建的 0 字节登录标记留在各 generation profile 里，不会造成影响，retire 时会随 generation root 一起删除。本单没有 schema 或数据迁移，但 R1–R5 会留下 ExoCore Message / RuntimeTurn 和 Runtime generation / artifact / 日志等痕迹，`git revert` 不会清除它们。测试会话记录按正常历史保留，不手工删除真实数据。
- **命中 wire / ExoCore 改动的停手条件时**：本单不续修，改走双仓锁步部署（无 active turn、Runtime 先启动），另行冻结契约。
- **#173**：#173 stage A 已合入 ExoCore main（`93c765b0`），它要求的 Runtime 冒烟就是 R4。R4 通过后，结果可同时回报给 #173 的验收方。

## 8. 已决事项

- **D1 不新增 capture fixture（Alicia 2026-12-20 已裁定）**：Issue 原文"只保存脱敏的结构化 fixture"一句作废。真机验证只按 §6.3 由 Alicia 走查；"现有 fixture replay"指原样跑仓库里已有的回放用例，不录新样本。
- **D2 顺序**：选择"先合入、再走查、不通过就 revert"，而不是"走查前先在 worktree 起 Runtime"。理由有两点：
  - Runtime 现在已经完全不可用，提前合入不会扩大风险。
  - `run-runtime` 以 `python -m exocore_runtime` 从主目录导入代码，要从 worktree 起服务就得临时改 alias 或 PYTHONPATH，这是额外的部署面。
- **D3 1.6.x 登录标记（Alicia 2026-12-20 批准最小方案）**：
  - Runtime 在每个 generation 隔离 profile 里自己创建 `.gemini/antigravity-unified-session`，作为 Runtime 拥有的 security artifact：普通 0 字节文件，每轮先 restore（原子重写、自愈）再 verify（校验最终状态），retire 时随 generation root 一起删除；
  - 不读取或复制真实 HOME 的文件，不复制账号、token 或凭据，OAuth 仍由 Windows 凭据管理器的 `gemini:antigravity-unified` 持有；
  - `HOME`、`USERPROFILE`、`AppData`、`XDG_*`、`TEMP` 继续全部隔离；
  - AGY 仍然只加载 Runtime 生成的 profile、prompt、hooks 和 MCP 配置。

---
起草：砚（claude-opus-5-5）— 2026-12-20
