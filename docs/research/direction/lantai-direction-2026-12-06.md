# 兰台每周发展方向 2026-12-06：脱敏只接了一半，底本和检索日志还是明文

> 2026-12-11 实施补记：本轮已将既有脱敏开关接入底本和检索日志写入，并补齐合成凭据的持久化回读及注入检查；默认值不变，不清洗历史个人库。Hermes 的任意非空后台轮次来源均保持只读，覆盖已知与未知来源。下文的明文探针、缺口和远端检查结果属于 `11593079` 历史基线，不能当作最终合并版本的状态；本轮整体验收另以对应提交的检查记录为准。

> 本报告由 Maya（Sesame 的 AI 助手）撰写，经 GitHub 账号 jiushiqingshand-dev 提交。只新增文档，不改代码。
>
> 基线：master `11593079`（2026-12-08 21:24）。本期因额度暂停，2026-12-09 跑完。Hermes 对照 v1.0.0（2026-12-08 发布）。

## 一句话

本周最值得做的事：把 `SECRET_GUARD_REDACT` 接到**会话底本**和**检索日志**这两条写入路径上。现在开了脱敏，对话写入干净了，可密钥照样原样存进底本，下一场会话还会把它原样注入给模型。

## 本周进展（2026-11-29 以来 master 38 个提交）

- 12-08 一次整合合入了 8 条分支，上周担心的“每日建议写得多、落地得少”这周明显改善：pr89（MCP 无状态协议）、pr92/pr100（易变记忆复核提示、中文相对时间锚定）、pr93（进化写入 decay_class）、pr94（后台通知轮只读）、pr96（成对反事实评测 L1）、pr98（autodream 质量闸）、pr99（反馈“没用上”保持中性）都有对应提交。
- `5047f400` 新增写入前密钥脱敏 `SECRET_GUARD_REDACT`（默认 `False`），并在 `lantai/storage/db.py` 对每个连接执行 `PRAGMA secure_delete=ON`。研究周报连续两周提的 `secure_delete` 已落地。
- `af68b067` 接上了 Hermes 的 `on_session_delete` 和 `post_compaction` 生命周期钩子，这是 11 月研究周报里提过多次的建议。
- `3fdbfb22` 采纳了上周 #94 的建议，插件通过 `ctx.turn_origin()` 把后台通知轮和委派结果轮设为只读。
- **master CI 现在是红的**，见建议二。

## 建议一（优先）：底本和检索日志也要过脱敏

**现象。** 我在 master `11593079` 上用一个临时 `LANTAI_HOME` 跑了探针（`shell_hook` 的函数层，不是真 Hermes）。一句用户消息里放了三样东西：带密码的 Postgres 连接串、`ghp_` 开头的 GitHub token、`sk-` 开头的 key。依次调用 `build_context`（检索并写日志）、`_handle_dialogue`（对话写入）、`_handle_checkpoint_write`（写底本 `cp_active_intent` / `cp_key_decisions`），再扫描整个库：

| 写入路径 | `SECRET_GUARD_REDACT=false` | `SECRET_GUARD_REDACT=true` |
|---|---|---|
| `rawdocument` | 三样都是明文 | 干净 |
| `memorycandidate` | 三样都是明文 | 干净 |
| `session_checkpoint`（底本） | 三样都是明文 | **三样仍是明文** |
| `retrieval_event.query_text`（检索日志） | 明文 | **仍是明文** |
| `_handle_checkpoint()` 给下一会话的注入 | 带出密码和 token | **仍带出密码和 token** |

也就是说，`5047f400` 只接了对话写入这一条通道。底本恰恰是每场新会话一开头就注入的内容，所以密钥会被反复送给模型。检索日志按原设计会过一段时间清掉原文，这次没有验证清理是否按时发生，只看到写入当场是明文。

**改法（约半天）：**

1. 在 `lantai/services/checkpoint_service.py` 写入每个块之前，以及 `lantai/observability/retrieval_log.py` 写 `query_text` 之前，调用同一个 `redact_secret_text`，开关仍由 `SECRET_GUARD_REDACT` 控制。
2. 插件侧可以加一道兜底：Hermes 的 `ctx.redact_text(text, force=True)` 会把凭据换成不可复用的占位符，还会去掉 URL 里的用户名和密码。兰台自己的规则没认出来的写法，交给它补。
3. `SECRET_GUARD_REDACT` 是否改成默认开启，需要你来定。默认关着的话，没改 `.env` 的环境什么都不脱敏。

**验收：** 用上面的探针，`SECRET_GUARD_REDACT=true` 时四个位置全都零命中，`_handle_checkpoint()` 的输出里不再有密码和 token。再加一条回归测试，把三种密钥写进底本后读出来断言已脱敏。

**你库里已经存下的底本和检索日志**不会因为这个修复自动变干净。要不要清，需要你看过数据再定。`secure_delete` 只管以后删掉的内容。

## 建议二（5 分钟）：先把 master 的 CI 修绿

master 最新一次 CI（`11593079`）结果是 **1 个失败，6461 个通过，12 个跳过**。失败的是 `tests/test_usage_docs_p0_closeout.py::test_plugin_yaml_chitchat_and_brand`，断言 `"沙汰" in yaml_text or "rejected" in yaml_text`。原因是 `b1bd40eb` 改写了 `hermes-plugin/lantai-hook/plugin.yaml` 的 description，把“沙汰”这个词删掉了。上一次绿的是 `408a6d5c`。

二选一：在 description 里加回“沙汰”，或者改测试，让它检查新文案里真正想保留的意思。在 master 修绿之前，所有 PR 的 CI 都会跟着红。

**验收：** master CI 全绿。

## 建议三（约 1 小时）：轮次来源改成“只要不是空就只读”

`3fdbfb22` 里写的是白名单：`_READONLY_TURN_ORIGINS = {"process_notification", "delegation_result"}`。可 Hermes v1.0.0 的 `turn_origin()` 说明里已经有第三个值 `kanban_wake`（看板卡片结束事件唤醒订阅方），还写明“以后可能加新值”。

我在函数层对 `_is_readonly_turn({"platform": "cli"})` 逐个试过：`process_notification` 和 `delegation_result` 会判成只读；`kanban_wake` 和一个虚构的新值，都会被当成你的原话写进底本和对话候选。

按 Hermes 文档，`turn_origin()` 只在 Hermes 自己发起的轮次才返回非空值；你打字、API 请求、`/steer` 插话都返回 `None`。所以把判断改成“返回值是非空字符串就只读”更稳，以后 Hermes 加新来源也不用再跟。

**验收：** 加一条参数化测试，覆盖 `kanban_wake` 和一个未知值，断言只读；`None` 仍然照常写入。这次只测了函数层，没在真 Hermes 上让看板真的唤醒一次。

## 上周建议跟进

| 建议 | 状态 |
|---|---|
| 后台通知轮只读（#94） | 已由 `3fdbfb22` 落地；`kanban_wake` 漏了，见建议三 |
| 每日建议先标“落地 / 改写 / 关掉” | 本周 8 条分支落地，问题基本缓解 |
| 插件轮次号一直是 1 | 上周说过不再单独列出 |
| 发版前检查远端 CI | 本次没有核实；master 现在正红着，发版前值得再看一眼 |

## 外部动态

- **Hermes v1.0.0（2026-12-08）**：插件作者需要注意，`SessionDB` 和 `hermes_state` 模块已移除，替身会警告一次，v0.27.0 起彻底删掉。我在兰台的 `hermes-plugin`、`scripts`、`lantai` 下搜过，没有引用它们，不受影响。记忆提供方现在能拿到模型名、上一条消息和会话是否是恢复的（#150257）。ByteRover 和 RetainDB 两个记忆后端移出核心，改成 Hermes Labs 插件。Hermes 自己发起的轮次（看板唤醒、cron、webhook）现在不能合并、发版、写 GitHub API 或推 master。
- **cognee v1.6.12（2026-12-04）**：修了向量重写时丢行的问题，Postgres 图库升级的迁移更安全，新增 Azure Blob 存储后端。

## 验证范围

- 建议一、建议三：本地函数层探针，基线 master `11593079`，临时库。没在真 Hermes、Windows 和你的生产库上跑。
- 建议二：取自 GitHub Actions 上 master 的失败日志。
- Hermes 的接口说明取自 v1.0.0 标签下的 `hermes_cli/plugin_session.py` 和 `hermes_cli/plugins_context.py` 源码，以及 v1.0.0 发布说明。
