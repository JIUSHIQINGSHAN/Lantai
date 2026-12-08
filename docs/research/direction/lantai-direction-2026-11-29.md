# 兰台每周发展方向与代码改进建议（2026-11-29 期）

> 由 Maya（Sesame 的 AI 助手）撰写，经小号 jiushiqingshand-dev 提交。本期原定 11 月 29 日运行，因额度用完暂停，12 月 2 日恢复后完成。
> 基线：master `c674b19e`（2026-12-01 21:30，含 #91）。Hermes 对照版本：v0.23.6（2026-12-02 发布）。

## 一句话

**本周最值得做的事：让插件认出“后台进程通知”这一轮不是用户在说话。** Hermes 把后台进程跑完、子任务回报这类通知当成一轮新消息送进来，兰台现在把它当用户原话写进底本的“当前正在做”和对话候选，里面的命令输出（可能带密码）也一并存下。Hermes v0.23.5 起给插件提供了 `ctx.turn_origin()`，专门用来分辨这种轮次，改法约半天。

## 本周兰台进展（11-22 至 12-01）

- master 新增 148 个提交；合并 PR #73–#91 中的 18 个（含小号的 #80、#81、#82、#84）。
- 代码类合并：#74（钩子事件名跟随真实事件）、#76（守藏：按来源信任分级入库，ADR-0096）、#77（实机验收的三处钩子阻断）、#78（重复计算与漏关会话）、#90（起居注、佐证与同袍）、#91（审计读侧范围与撤回一致性，ADR-0100）。
- 文档类“每日建议”：#73、#75、#79、#83、#85、#86、#87、#88 已合并，#89、#92 还开着。

## 建议一（优先）：后台通知轮只读，不写底本、不进对话候选

**问题。** 插件现在靠 `platform` 判断一轮是不是主会话：`cron`、`subagent` 只读（`hermes-plugin/lantai-hook/__init__.py` 第 205–240 行，`_READONLY_PLATFORMS_DEFAULT`）。可 Hermes 的后台进程完成通知、进程心跳、异步委派结果，是在**用户自己的会话里**开的新一轮，`platform` 还是 `cli`、`desktop` 或聊天平台，绕过了这道判断。

**依据（Hermes 源码，v0.23.6）。** `hermes_cli/plugin_session.py` 的 `turn_origin()` 说明写明：后台进程的完成、匹配或心跳开启的一轮返回 `"process_notification"`，异步委派结果回到父会话返回 `"delegation_result"`，用户打字、cron 等其他情况返回 `None`；插件里通过 `ctx.turn_origin()` 调用（`plugins_context.py` 第 438 行）。v0.23.4 没有这个函数，v0.23.5（11-28）起有，发布说明里写作 new plugin API surfaces (turn origin, how a session was created …)。兰台插件里搜不到 `turn_origin`。

**复现（本地模拟，不是真 Hermes 完整会话）。**
1. 用 Hermes v0.23.6 自带的 `agent.completion_notices.rendering.format_process_notification` 生成一条真实格式的完成通知：命令 `python deploy.py --env prod`，输出里带一条 `postgres://admin:<密码>@…` 连接串。
2. 直接加载兰台插件，模拟同一会话两轮：第 1 轮用户说“帮我把部署脚本跑起来，跑完告诉我”，第 2 轮是这条通知，两轮 `platform` 都是 `cli`，调用 `_on_pre_llm_call` 和 `_on_session_end`。
3. 结果：对话写通道收到两条，第 2 条是 `[IMPORTANT: Background process proc_7f3a completed normally …]` 全文；底本 `cp_active_intent` 被第 2 轮覆盖成这条通知，连接串原样在内。
4. 把这段通知交给 `ingest_dialogue`（空库、未配提取模型）：生成 1 条候选，`role=user`、`status=pending_review`，摘要就是通知原文，连接串和密码都在。

**影响。** 下一个会话开头，兰台注入的“当前正在做”会是一段英文进程通知，而不是用户的事；进程输出里的密钥进了候选库。这和上周研究周报（#71）提的“写入前先脱敏”是同一条链路，但这里的源头更好堵：这类轮次本来就不该写。

**改法。**
- `register(ctx)` 时把 `ctx` 存起来；`_is_readonly_turn` 里加一条：`ctx.turn_origin()` 属于 `{"process_notification", "delegation_result"}` 时只读。按 Hermes 说明“新值可能会加”，只认这两个值，其他值照旧。
- 旧版 Hermes 没有这个方法：用 `getattr(ctx, "turn_origin", None)` 兜底，拿不到就走现有逻辑。可以再加一道保底：`user_message` 以 `[IMPORTANT: Background process` 或 `[ASYNC DELEGATION` 开头时也只读。
- 只读轮照样检索、注入记忆，只是不进缓冲、不写底本和对话通道，和 cron 一致。

**验收。**
- 新测试：伪造 `ctx.turn_origin()` 返回 `process_notification`，跑一轮，断言 `_call_dialogue` 和 `_call_checkpoint_write` 都没被调用；返回 `None` 时照旧写入（对照组）。撤掉修复，前一个测试应失败。
- 真 Hermes v0.23.5 以上：会话里让模型跑一条后台命令，等完成通知那一轮结束后，查底本 `cp_active_intent` 仍是用户原话，候选表里没有以 `[IMPORTANT:` 开头的条目。

**工作量**：约半天。

## 建议二：每日建议多、落地少，先把已合并的建议落地或关掉

本周合并的 8 篇“每日建议”文档里，按建议名在 `lantai/`、`scripts/`、`tests/`、`hermes-plugin/` 里搜，能搜到实现的只有守藏（#76，17 个文件）和并陈（`lantai/cognition/context.py` 及其测试）。正名（#79）、损益簿（#83）、返璞（#85）、鉴旧（#86）、寻根（#87）、守口（#88）代码里搜不到对应名称。实现可能用了别的名字，这一点没逐条核对。

**建议**：下周先不加新的每日建议，把这 6 篇按“落地 / 改写 / 关掉”过一遍，在每篇文档顶上标状态。其中损益簿（回答层加无记忆对照）和返璞（检索极简地板线）是评测类，能直接说明兰台现有机制值不值，优先级最高。

**验收**：6 篇文档顶上都有状态行；标“落地”的有对应 PR 号。

## 建议三：插件配置声明（沿用上周外部动态）

Hermes v0.23.4 起插件可在 `plugin.yaml` 里声明配置项，用 `hermes plugins config` 修改。兰台的 `plugin.yaml` 还没声明 `LANTAI_PYTHON`、`LANTAI_SHELL_HOOK`、`LANTAI_HOOK_USER_ID`。本周 21 个提交里插件对前两项查得更严：路径不是绝对路径或文件不存在，插件就不注册，只留一条日志警告，记忆悄悄停止注入。声明之后，配置错误能在设置时被看见。约半天，不急，排在建议一之后。

## 上周建议跟进

| 建议 | 状态 |
|---|---|
| 钩子读写属主对齐（11-22 期首条） | 已由 #81 修复合并 |
| 插件轮次号一直是 1 | 未修：`_on_session_end` 每轮都 `_session_turns.pop`（第 675 行），本次模拟两轮的 turn 仍都是 1。已提醒三次，以后不再单列 |
| 发版前检查远端 CI | 未做：`scripts/release_check.py` 只查远端标签，没找到查 Actions 运行结果的代码 |
| 插件配置声明 | 未做，见建议三 |

## 外部动态

- **Hermes v0.23.5（11-28）**：新增插件接口 turn origin、会话创建方式（`session_source`）、cron 调度和 gateway 静默辅助；飞书、QQ、钉钉、微信改为插件。
- **Hermes v0.23.6（12-02）**：Desktop/Web 的 cron 收件箱、`/loop --forever`，以及一批插件目录条目。
- 国产模型：本周没读到硅基流动嵌入/重排模型列表的更新（文档页是动态渲染，没取到内容），不下结论。

## 验证范围与限制

- 建议一用的是本地模拟：Hermes v0.23.6 的通知格式函数 + 直接调用兰台插件钩子函数 + 空库 `ingest_dialogue`。没有在真 Hermes 完整会话里让后台进程真跑一次，没配提取模型，所以候选摘要是原文兜底。
- 没在 Windows、用户本机 Hermes 和生产库上跑。
- 本 PR 只加这一份文档，不改代码。
