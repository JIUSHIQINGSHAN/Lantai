# 宿主接入协议（Host Hook Protocol）

**状态**：当前契约的权威描述（活的规格）
**实现**：`lantai/integrations/host_protocol.py`（归一化层）+ `scripts/shell_hook.py`（宿主实现）
**决策沿革**：[ADR-0006](adr/0006-shell-hook-contract.md)（Shell Hook 注入契约，时点决策快照）
**回执链**：[ADR-0049](adr/0049-receipt-chain.md)

DSH 的 MCP 工具调用适配另见 [DSH 归因适配包](../integrations/dsh-lantai/README.md) 与 [ADR-0088](adr/0088-ingest-attribution-and-stage-monitor.md)：其逐调用 metadata 通过 Python bridge 映射到 REST body，不依赖本文件的 Shell Hook 帧。工具调用归因不表示自动采集每轮对话，也不赋予读取权限。

> 本文件与 ADR-0006 分工：ADR 记录**当时为何这样定**（时点决策），本文件记录**现在长什么样**（当前契约）。实现变更须同步本文件；ADR 不追溯改写。

---

## 1. 形态与调用方式

宿主以**子进程**方式调用兰台 hook，走 **NDJSON**（一行一个 JSON 请求 → 一行一个 JSON 响应）：

```
stdin:  {"query": "部署怎么做", "session_id": "sess-1"}
stdout: {"context": "...", "evidence": [...], "event_id": "rev_...", "request_id": "req_..."}
```

两种运行模式：

| 模式 | 命令 | 用途 |
|---|---|---|
| 单次 | `python scripts/shell_hook.py` | 读一次 stdin → 写一次 stdout |
| 常驻 | `python scripts/shell_hook.py --serve` | NDJSON 循环，每行一请求一响应；热进程消除冷启动 |

**I/O 编码**：进程启动即强制 stdin/stdout 为 UTF-8。Windows 默认 GBK 解码会让中文变乱码（「你好」→「浣犲ソ」）致检索零命中——此步不可省。

**宿主标识 `LANTAI_HOST`（宿主侧必须设置）**：hook 按环境变量 `LANTAI_HOST` 决定响应帧形状（见 §4.1）。**不设置 = 直通兰台自有形状**（`{"context": ...}`）。故：

| 值 | 行为 |
|---|---|
| 未设置 / 空 / `hermes` | 直通兰台自有形状 |
| `claude-code` / `codex` | 包成 `hookSpecificOutput.additionalContext` |
| `openclaw` | 直通兰台自有形状；原生插件映射成宿主 `prependContext` |

一个由本协议实现的新宿主**必须**在调用 hook 时设置 `LANTAI_HOST`，否则拿不到 `additionalContext`，注入静默失效。安装脚本生成的命令已包含该设置。

**事件名跟随真实事件（v0.70 起）**：宿主输入帧里的 `hook_event_name` 现在随请求归一化
（`HostRequest.event`），响应帧的 `hookSpecificOutput.hookEventName` 取**这一帧的真实事件**，
不再按宿主写死。Claude Code 2.1.330 真机实证：事件名与触发事件不一致时整帧被当作错误
丢弃，此前 `SessionStart` 注入的会话底本因此从未到达模型。帧里没有 `hook_event_name`
（Hermes、手工帧）时回落到本表宿主默认值，旧行为逐字不变。

只有**注入白名单**事件会被包装：`SessionStart` / `UserPromptSubmit` / `SubagentStart`。
未指定显式控制动作的 `Stop` / `SessionEnd` / `PreCompact` / `SubagentStop` /
`Notification` 帧归为内部 `noop` 动作，立即返回 `{}`，不调用上下文构建或启动后台线程；
此分类与 `LANTAI_HOST` 无关。显式控制动作（如 `backfill` / `dialogue`）仍优先处理，
控制面应答原样返回。其他非白名单事件保留既有宿主守卫与响应适配行为。

**`SessionStart` 帧自动读底本**：该事件不带 `prompt`，若按空查询回落，只会拿到画像
兜底帧。故「声明了 `SessionStart` 且确实没有查询串」的帧转 `checkpoint` 动作，注入上次
会话五段快照。

**钩子预算**：冷启动宿主（Claude Code / Codex 每个事件新起子进程）在本机实测
2.5–4.8s，默认 `SHELL_HOOK_TIMEOUT=2` 会把每轮降级成画像兜底（无 `event_id`，回执链断）。
安装脚本生成的命令已 `setdefault` 为 8 秒，显式环境变量优先。

预算同时约束**意图分类**（v0.70 起）：检索链把 `SHELL_HOOK_TIMEOUT × 0.85` 的余量按
25% 分给 `classify_intent`，超预算回落 `DEFAULT_INTENT`。此前意图分类不吃预算，本机实测
一次 LLM 调用 11.0s，8 秒墙下每轮超时降级、`event_id` 丢失（真机对照：10.5s → 5.9–6.4s）。

**钩子读取属主（v0.70 起，可选）**：钩子进程默认以 `user_id="default"` 读库。真实库里
历史记忆可能挂在别的属主下（HTTP 环境密钥写入的是 `api_key`），且可能全是 `verbatim`
类型（`VERBATIM_IN_RECALL` 全局默认关）。两项不满足时钩子检索会**结构性零命中且不报错**。
宿主可为钩子进程显式设置：

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `LANTAI_HOOK_USER_ID` | 空 | 空 = 旧行为（收敛成 `default`）；非空 = 以此属主读 |
| `LANTAI_HOOK_ROLE` | `user` | `admin` 才享全表口径 |
| `LANTAI_HOOK_VERBATIM_IN_RECALL` | 未设 | 未设 = 沿用全局；`true`/`false` 显式覆盖 |

**不自动探测属主**：与 MCP 侧 `_principal_from_params` 同一纪律——猜错等于把别人的
查询挂到另一个人头上。要看见非 default 属主的记忆，必须由运维显式配置。

---

## 2. 动作（actions）

请求按 `type` 字段分派；**无 `type` 或 `type` 未匹配时回落 `query`**（例外：声明了
`hook_event_name == "SessionStart"` 且没有查询串的帧转到 `checkpoint`；上述五种非注入
生命周期事件转到 `noop`）。显式控制动作优先于这些事件分类；Hermes 的 `pre_llm_call`
查询及其他事件的既有空查询语义不变。

| 动作 | 触发 | 用途 |
|---|---|---|
| `query`（缺省） | 无 `type`，或 `type` 未匹配（查询字段缺省按空查询处理） | 检索并注入上下文（读路径） |
| `noop`（内部分类） | 无匹配控制动作，且事件为 `Stop` / `SessionEnd` / `PreCompact` / `SubagentStop` / `Notification` | 保留事件名和空查询，直接返回 `{}`，不启动工作线程 |
| `dialogue` | `"type": "dialogue"` | 写入一轮对话（写路径） |
| `backfill` | `"type": "backfill"` | 注入回执：哪些召回记忆真被用上 |
| `retrieval_veto` | `"type": "retrieval_veto"` | 否决作废：这一轮被宿主否决，作废其检索事件（ADR-0084） |
| `checkpoint` | `"type": "checkpoint"` | 读取上次会话五段快照（底本注入） |
| `checkpoint_write` | `"type": "checkpoint_write"` | 落五段快照（会话结束） |
| `session_purge` | `"type": "session_purge"` | 精确清理已删除会话的暂存来源（本地可信控制面，ADR-0106） |
| `use_check` | `"type": "use_check"` | 回答后核验采用迹象，与注入次数分账（ADR-0107） |

### 2.1 `query`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `query` / `message` / `prompt` | str | 其一 | 查询串，按 `query` > `message` > `prompt` 回退 |
| `hook_event_name` | str | 否 | 宿主事件名（≤64 字符、无控制字符）；决定响应帧的事件名与是否注入，坏值置空不拒帧 |
| `extra.user_message` | str \| list | 否 | **Hermes shell hook 原生线格式**：顶层三字段都缺、且 `hook_event_name == "pre_llm_call"` 时按它取查询串（Hermes v0.23.1 把事件参数全放在 `extra` 里）；多模态轮是 content parts 列表，取其中 text 段拼接。其他 `hook_event_name` 不读 |
| `session_id` | str | 否 | 会话标识，经归一化；非法 → 不落（宁 miss） |

**响应**：

| 字段 | 说明 |
|---|---|
| `context` | 注入上下文（含樊篱包裹的记忆正文）；检索未发生（空/超短查询、闸门 no_signal、零命中、异常）时返回**画像兜底帧**——只有 `context` 键（樊篱声明 + 常驻画像），零命中且事件落库成功时还带 `event_id`（见下），无 `evidence` / `request_id` |
| `evidence` | 被注入记忆的 `[{id, content, score}]` |
| `event_id` | 本次检索事件标识，**回执/否决凭据**；零命中且事件落库成功时同样带出（v0.68 票 01——DLP 否决零命中轮时插件据此构造 `retrieval_veto` 帧） |
| `request_id` | 本次注入调用整体标识（回执对账用，ADR-0049）；零命中分支不生成，如实不带 |

**命中为空（事件落库成功）→ 画像兜底帧且带出 `{event_id}`（与 REST/MCP 零命中分支同口径，v0.68 票 01）；查询过短（≤ `SHELL_HOOK_MIN_CHARS`，默认 3，不落事件）或异常 → 画像兜底帧无 `event_id`（`_persona_only`，v0.65 D-04）：仅含 `context`（樊篱声明 + 常驻画像），无 `evidence` / `request_id`；未配置常驻画像时才退回 `{}`。**
宿主侧判定「这轮有没有真实检索」应看 `event_id` 是否存在，不要用 `context` 键存在与否判断。

### 2.2 `dialogue`

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `text` | str | 是 | 对话文本；空/纯空白 → 整帧拒绝（`{}`） |
| `session_id` | str | 否 | 缺省 `""`；经归一化 |
| `turn` | int | 否 | **1-based**；0/负数/非整数/布尔 → 视为无（`None`） |

响应：`{"ok": true, ...}`；失败/超时 → `{}`。

### 2.3 `backfill`（回执）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `event_id` | str | 是 | 注入时返回的 `event_id` |
| `used_ids` | list[str] | 是 | 真被用上的记忆 id；**整体覆盖语义** |
| `request_id` | str | 否 | 与事件列核对，不一致只记日志不拒绝（归属以 `event_id` 为准） |

**`used_ids` 为空、非列表、或含非字符串元素 → 整帧拒绝（`{}`）**——空表回执会抹掉既有弱标注，故拒绝而非接受。

响应：`{"ok": true, "event_id": ..., "used_count": N, "receipt_status": "acked"}`；失败 → `{}`。

### 2.4 `checkpoint` / `checkpoint_write`

| 动作 | 字段 | 说明 |
|---|---|---|
| `checkpoint` | 无 | 读上次会话五段快照；无快照/异常 → `{}` |
| `checkpoint_write` | `session_id`（str）、`blocks`（dict） | 缺任一或类型错 → `{}` |

> **已知不一致（如实登记）**：`checkpoint_write` 的 `session_id` **不**经归一化函数（`query`/`dialogue` 经）。此为抽取前的既有差异，为免改变已落库的来源链值而保留。后续如需统一，须评估存量数据迁移。

### 2.5 `retrieval_veto`（否决作废，ADR-0084）

宿主否决了一轮（如 DLP 拦截密码，`pre_llm_call` 返回 `{"action": "block"}`）——该轮从未发给模型。此帧作废那一轮的检索事件：服务端 `mark_vetoed` 抹 `query_text`/`query_norm_hash`（低熵秘密的哈希就是可验证口令）、清 `used_ids`、置 `receipt_status="vetoed"`（终态，见 ADR-0049 状态机扩展）。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `event_id` | str | 是 | 被否决轮回执凭据；缺失/空/非字符串 → 整帧拒绝（`{}`） |

响应：`{"ok": true, "event_id": ..., "vetoed": bool}`。`vetoed=true` 表示发生了状态转移；`vetoed=false` 为幂等重放或事件不存在——**如实上报，不编造成功**；失败/超时 → `{}`。

回执链配套语义（ADR-0084）：`vetoed` 是终态，迟到的 `backfill` 不把它拖回 `acked`、不回写保活计数；`missed` 扫描不碰它；可追溯报告单列计数。注入侧约定：插件把回执延后到 `on_session_end`（确认未被否决才发），被否决轮发本帧而非回执——假注入计数从根上不产生。

### 2.6 `session_purge`（会话删除，ADR-0106）

请求：`{"type":"session_purge","session_id":"sess-1"}`。标识必须原样非空，
最长 128 字符，无首尾空白、控制字符或 Unicode 代理字符；非法整帧返回 `{}`，
不裁剪或模糊匹配。成功响应 `{"ok":true,"session_id":"sess-1"}`，未知会话也
幂等成功；异常或超时 `{}` 不代表清理完成。

单事务删除目标底本和未晋升候选，抹检索原话、归一化哈希和回执内容并置
`vetoed`，阻断待执行关联提案。独占原文及分块删除；共用、已晋升来源保留。
正式记忆保留并标注来源删除，在案牍待复核。详见 [ADR-0106](adr/0106-hermes-session-lifecycle.md)。

Hermes 插件注册 `on_session_delete`：仅 `delete`、`prune`、`ghost_prune`、
`profile_repair` 清理 `session_id` 和 `deleted_ids` 中去重的合法标识；`archive`、
`empty_sweep` 和未知原因不动。缓冲直接丢弃，绝不写出已删消息。回调不是广播，
只在执行删除的进程触发，也不保证恰好一次；插件先把内容为空、只有标识的请求
写到数据目录的 `pending-session-purges/`，服务启动时补做，成功后才移除。

`post_compaction(session_id, old_session_id="", ...)` 只重置当前会话的底本注入
标记，空旧标识表示原地压缩；下一轮现读最新底本，只注入一次。失败或该轮被
否决不消耗补注资格。压缩回调不写对话、底本或回执；只读轮策略保持不变。

---

### 2.7 `use_check`（回答采用观察，ADR-0107）

请求：`{"type":"use_check","event_id":"rev_...","evidence_ids":["mem_..."],"response":"避开花生。"}`。
`event_id` 必须为非空字符串；`evidence_ids` 为 1–200 个非空字符串，去重；
`response` 为非空字符串，最多 200000 字符。非法整帧返回 `{}`，不回落查询。
只有已确认注入的事件可观察；逐条取事件召回、注入回执与本帧证据的交集，
跳过不存在和已归档记忆，否决事件不写。响应包含 `ok`、`event_id`、观察到的
`used_ids`，不覆盖原来的注入回执。

自动观察经统一文本规范化后用分词重合判断；英文不匹配单词内部子串，
有数字的记忆须全部数字一致。结果只表示词面采用迹象，不证明因果依赖。
观察写入既有反馈账本：`id="use_"+sha256(event_id+NUL+memory_id)`，
`used` 表示命中，`helped/user_accepted=false`、`score_delta=0`，不调整记忆权重
或显式反馈次数；`query` 为空、`session_id` 取事件，回答原文不持久化。
同事件同记忆只存一次；报表统计观察时应按 `use_` 前缀筛选，不把它视为人工负反馈。
考功巡检报告的 `answer_use` 列表逐记忆给出 `observed_count`（观察次数）、
`used_signal`（词面命中次数）；只覆盖本次可见且纳入巡检的记忆，不参与评分。

可选 `feedback` 是可信调用方明确提供的逐记忆布尔标记，例如
`{"mem_...":{"helped":true}}`；仅接受 `helped`、`user_accepted`，不从回复文字
或 `completed` 推断。Hermes 未提供这些标记时只观察、不产生显式反馈。
只有首次观察可经既有反馈入口提交标记，省略仍传 `None`，不当成拒绝。

Hermes `post_llm_call` 仅按精确的会话、轮次标识挂载回答及标记；缺失标识不猜测。
插件最多保留回答前 20000 字符，文字和回答合计受每会话 200000 字符上限约束。
余量不足只截回答，不挤掉原消息和否决凭据。
`on_session_end` 先排除否决轮，再发送注入回执与本帧；只读轮不挂载、不发送。
无回答或旧宿主没有轮次标识时继续只发原有注入回执。进程中断可能漏观察，
不补造采用或负反馈。

## 3. 超时与降级

| 设置 | 默认 | 适用 |
|---|---|---|
| `SHELL_HOOK_TIMEOUT` | 2s | `query` / `backfill` / `use_check` / `retrieval_veto` / `checkpoint` / `checkpoint_write` |
| `SHELL_HOOK_DIALOGUE_TIMEOUT` | 30s | `dialogue`（含 LLM 提取） / `session_purge`（数据库清理） |

- **超时按通道分型**（v0.65 D-04）：写与簿记通道（`dialogue` / `backfill` /
  `retrieval_veto` / `checkpoint` / `checkpoint_write` / `session_purge`）超时 → `{}`——部分结果比
  无结果更危险（误导 LLM）；`query` 通道例外：带 `_query_fallback` 兜底，超时
  降级返回画像帧（置顶画像无检索依赖，不该被检索超时连带丢弃）。
- **超时轮的迟到事件就地收尾**：宿主超时拿到的是兜底画像帧（**不带 `event_id`**），
  daemon worker 跑完仍会把该轮原话落成 pending 事件，宿主永远补不了回执/否决帧——
  服务端在超时回调里对该事件执行 `mark_abandoned`（pending→missed 并抹原话，
  ADR-0084 §2.6），原话不留库。
- **异常一律静默降级**：hook 绝不抛异常、不拖垮宿主。
- **例外：`dialogue` 缺表自愈**（v0.70 起）：命中 `no such table` 时补跑一次 `init_db()`
  并重试；仍失败返回 `{"ok": false, "error": ...}`（写路径结果不翻译，宿主看得见失败），
  其余异常保留零侵入 `{}` 但记日志。此前真实库滞后于代码 schema 时，该通道静默返回
  `{}`，与「通道没开」完全同形。自愈是 `lantai.storage.schema_guard` 的单一真源，
  REST `/dialogue` 与 `/dialogue/async` 同源受益；同一 engine 只付一次 `init_db` 代价，
  锁冲突/磁盘满等非缺表错误不重试。
- **畸形/非对象 JSON 帧**（`null`/`[1,2]`/`123`/`"str"`）→ `{}`。常驻模式下逐个降级，**进程不被打死**。
- **常驻循环逐帧兜底**（v0.70 起）：任何未预期异常（含密钥闸门拒绝、协议/适配层回归）
  也只降级该帧为 `{}` 并记 stderr，serve 子进程不退出——否则一帧坏会让宿主之后每轮
  都冷启动重来（就绪探测约 15s）。
- **单宿主故障隔离**：任一宿主的坏帧/超时不影响其他宿主与服务端。

---

## 4. 宿主矩阵

| 宿主 | 通道 | 计入命令钩子矩阵 |
|---|---|---|
| **Hermes** | 既有插件（`hermes-plugin/lantai-hook/`） | ✅ |
| **Claude Code** | `type: command` 钩子（`SessionStart` / `UserPromptSubmit`） | ✅ |
| **Codex CLI** | hooks.json / `config.toml [hooks]`（须开 `features.hooks`） | ✅ |
| **OpenClaw** | 原生生命周期插件 → NDJSON（见接入包） | 原生插件另验，不计命令钩子 |
| **DSH** | MCP 归因桥接插件；核心记忆/采集有独立开关 | 不计命令钩子 |
| **Antigravity** | 通用 MCP stdio；本仓无专用 Hook | 不计命令钩子 |
| **Cursor** | 本仓安装器只生成静态规则（`AGENTS.md` + `.cursor/rules/*.mdc`） | ❌ **降级档** |

**Cursor 为何不计入**：本仓沿用调研时的**静态规则注入**适配（无运行时检索、无回执），由 `scripts/install_host_hooks.py --host cursor` 生成。此表描述仓库实际实现，不据历史调研断言客户端当前不存在其他能力。

OpenClaw 的配置、运行身份、原话采集和延后回执约束见 [原生接入包](../integrations/openclaw-lantai/README.md)。Hermes 的 `LANTAI_PYTHON` / `LANTAI_SHELL_HOOK` 显式覆盖必须为存在的绝对文件，坏覆盖不回落；插件固定子进程宿主为 `hermes`，不继承父进程的 `codex` 包装模式。

**Codex 阻塞语义不依赖**：官方 config-reference 未载其返回值/阻塞语义（未确认），本协议只覆盖**读路径注入**，不基于未确认项做实现。

### 4.1 宿主侧接入方式

Claude Code/Codex/DSH 的新配置推荐先用 [三宿主生成器](../integrations/mirasim-lantai/README.md) 预览，旧安装器继续保留。生成器默认不写文件，`--output` 仅写全新审阅目录；Windows 命令 Hook 拒绝命令解释器特殊字符（包括括号），MCP 的实参数组不受此限制。三宿主入口没有 `lantai mcp` 子命令，使用 `configure.py` 生成的 `entry.py mcp` 或已安装的 `lantai-mcp`。

`scripts/install_host_hooks.py --host <宿主>` **默认只打印**配置片段（不写宿主目录，宁 miss 不脏写）；`--write` 才落盘并打印落点（落点已存在则拒绝覆盖）。

| 宿主 | 落点 | 片段要点 |
|---|---|---|
| `claude-code` | `.claude/settings.json` | `hooks.UserPromptSubmit` → `type: command` |
| `codex` | `.codex/hooks.json` | `features.hooks: true` + `hooks.UserPromptSubmit` |
| `cursor` | `.cursor/rules/lantai.mdc` | 静态规则（`alwaysApply: true`），**降级档** |

**响应形状差异**：Hermes 直接消费兰台自有形状（`context`/`evidence`/`event_id` 顶层）；Claude Code 与 Codex 走 `hookSpecificOutput.additionalContext` 通道，兰台元数据（`event_id`/`request_id`/`evidence`）作为**顶层兄弟字段**带出——宿主侧 wrapper 捕获 `event_id` 供稍后回执。未知顶层字段在 CC `UserPromptSubmit` 上被静默忽略（仅记 debug 日志），不报错。**但 `hookSpecificOutput.hookEventName` 是强校验项**——与触发事件不一致时整帧被视为错误丢弃（2.1.330 真机实证），故事件名必须取真实事件（见 §1）。附：`Stop` 事件另有严格校验，本协议不用该事件。

**写路径结果不翻译**：`backfill`/`dialogue`/`checkpoint*` 的控制面应答（含 `receipt_status`）原样返回——包成 `additionalContext` 会抹掉宿主侧所需的字段。

---

## 5. 接一个新宿主

1. 读本文件，确认宿主有命令钩子入口（无则只能走降级档）；
2. 写一个**薄帧映射**（宿主的字段名 → 本协议字段名；无改名需求则直通）；
3. 用真实协议帧跑冒烟（注入 → 回执 → 故障隔离三步）；
4. 在 §4 表格登记，注明是否计入命令钩子矩阵。

归一化层不含业务逻辑、handler 不含协议逻辑——接新宿主只加映射 + 配置，不动协议核心。
