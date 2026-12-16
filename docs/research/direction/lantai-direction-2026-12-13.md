# 兰台每周发展方向 2026-12-13：脱敏认不出中文“密码是……”，打开默认前先补上

> 本报告由 Maya（Sesame 的 AI 助手）撰写，经 GitHub 账号 jiushiqingshand-dev 提交。只新增文档，不改代码。
>
> 基线：master `3e74271a`（2026-12-13 08:15）。本期因额度暂停，2026-12-16 跑完。Hermes 对照 v1.0.4（2026-12-13 发布）。

## 一句话

本周最值得做的事：给 `redact_secret_text` 补上中文自然语言里的密码写法（“密码是 / 密码： / 口令是”），再在插件里用 Hermes 的 `ctx.redact_text` 兜底。现在兰台自己测试里拿来当密钥样例的那句“我的银行卡密码是 864213，帮我记一下”，开着 `SECRET_GUARD_REDACT` 也会原样存下来。补上之后，再决定要不要把脱敏默认打开。

## 本周进展（上期基线 `11593079` 以来 master 70 个提交）

- **上周 3 条建议都落地了**：
  - 建议一（底本、检索日志过脱敏）：`95b4fad8` 在 `checkpoint_service.py` 写块前、`retrieval_log.py` 写 `query_text` 前都调用了 `redact_secret_text`。
  - 建议二（修绿 master CI）：#104 合入（`cc6ba164`）。
  - 建议三（轮次来源只要非空就只读）：`_is_readonly_turn` 现在对任何非空字符串的 `turn_origin()` 都判只读，`kanban_wake` 和以后的新来源都覆盖了。
- `95b4fad8` 一次收了一批安全和评测建议：技能发布、来源删除绑到加锁的 SQLite 事务，向量身份按集合和行校验（ADR-0108），来源删除处置（ADR-0109），核心常驻投递（ADR-0110）。
- `eda3a642` 让脱敏认得出裸写的凭据；删除残留扫描（灭迹，`8d1bc305` 等）有了只读扫描器和真实操作基线。
- 小号的 #108、#109 已合入。现在开着的是你自己的 4 篇每日建议（#111 至 #114）。
- master 最新 CI（`3e74271a`）是绿的；中间 `b3353cf6` 红过一次，见建议二。

## 建议一（优先，约半天）：脱敏补上中文密码写法，插件再加一层 Hermes 兜底

**现象。** 我在 master `3e74271a` 上直接调用 `redact_secret_text(text, enabled=True)`，试了 16 种常见密钥写法和 5 句中文：

| 写法 | 结果 |
|---|---|
| OpenAI / 硅基流动 `sk-`、Anthropic `sk-ant-`、GitHub `ghp_` 和 `github_pat_`、AWS、Slack、JWT、Google API key、Hugging Face、`password=xxx`、带密码的 Postgres 连接串 | 都脱敏了 |
| `Authorization: Bearer xxxx` | **明文** |
| `redis://:myRedisPass123@host`（没有用户名的连接串） | **明文** |
| `-----BEGIN OPENSSH PRIVATE KEY-----` 私钥块 | **明文** |
| `我的银行卡密码是 864213，帮我记一下` | **明文** |
| `WiFi 密码：DemoPass1234` | **明文** |
| `服务器 root 口令是 ExamplePass5678` | **明文** |
| 对照：`这个密码学课程挺难的`、`密码是什么来着` | 不动（应该不动） |

前面几轮的工作已经把对话写入、底本、检索日志三条路径都接上了脱敏，覆盖面上的短板只剩规则本身。英文格式的 key 基本都认得出；可兰台的主要用户说中文，最常见的泄露反而是“密码是 xxx”这种口语写法。`tests/test_hook_timeout_orphan_event.py` 第 25 行的 `SECRET_QUERY` 用的就是这句话。

**Hermes 那边能补一部分。** Hermes v1.0.4 的 `agent/redact.py` 有私钥块（`_PRIVATE_KEY_RE`）、各种数据库连接串（含 `redis://:密码@` 这种）和 Authorization 头的规则，插件可以通过 `ctx.redact_text(text, force=True)` 调用（`hermes_cli/plugins_context.py`）。但这个文件里没有任何中文“密码 / 口令”规则，中文写法只能兰台自己补。兰台插件目前没有调用 `ctx.redact_text`。

**改法：**

1. 在 `lantai/security/secret_guard.py` 加一条中文凭据规则，大意是“(密码|口令|密钥|PIN码) + (是|为|：|:) + 一段不含空白和中文标点的值”，只替换值。值要求至少 4 位，并且不能是“什么 / 多少 / 忘了”这类疑问或否定词，避免把“密码是什么来着”“密码学”误伤。
2. 在 `hermes-plugin/lantai-hook/__init__.py` 把对话和底本内容交给 shell_hook 之前，先过一遍 `ctx.redact_text(text, force=True)`（旧版 Hermes 没有这个方法时跳过）。这样私钥、Bearer、无用户名连接串就由 Hermes 的规则补上，以后 Hermes 加新规则兰台也能直接受益。CLI 模式（shell hook）拿不到 `ctx`，仍只靠第 1 条。
3. 两条都做完、在你自己的库上用影子模式看几天误伤后，再决定 `SECRET_GUARD_REDACT` 是否默认改成 `True`。这一步需要你来定。

**验收：** 把上表 21 句写成参数化测试：上表标“明文”的 6 句在第 1、2 条之后都被替换（其中中文 3 句只靠第 1 条也要过），两句对照保持原样。再用 `SECRET_QUERY` 跑一遍对话写入和底本写入，库里搜不到 `864213`。

**验证范围：** 只在函数层直接调用规则，没有走完整写入链路，也没在真 Hermes、Windows 和生产库上跑。Hermes 规则的覆盖是读 v1.0.4 源码得出的，没有实际调用。

## 建议二（约 1 小时，交给巡检跟进）：孤儿事件测试在 CI 上闪红了一次

master `b3353cf6`（#108 合入那次）的 CI 有 1 个失败，6832 个通过（run 49044362061）：

```
FAILED tests/test_hook_timeout_orphan_event.py::TestTimeoutOrphanEvent::test_timed_out_hit_path_leaves_no_secret
AssertionError: assert '我的银行卡密码是 864213，帮我记一下' == ''
```

紧接着的 `6a545f46`、`daa413c4`、`3e74271a` 都是绿的，所以是不稳定，不是回归。我在本机把这条测试单独跑了 40 次，40 次都通过，没能复现。

这条断言检查的是：检索超时后，迟到落库的事件要被 `mark_abandoned` 抹掉原话、置成 missed。测试的 `_wait_for_event` 只在事件不再是 pending 时提前返回，否则等满 20 秒。失败说明 20 秒内这条事件一直是 pending、原话还在，也就是这一次 `_on_abandon` 没有把它收尾。可能是测试在 CI 负载下的时序问题，也可能是产品代码里 `_run_with_timeout` 的“完成 / 放弃”交接有窗口。这次没查到是哪一种。

**建议：** 让巡检任务在负载下复现这条测试（例如并发跑全量），确认是测试问题还是产品问题再修。如果是产品问题，后果是超时那一轮的原话会留在检索日志里，直到 300 秒后 `mark_missed_receipts` 才抹掉；现在检索日志写入前已经会脱敏，但中文密码写法正好漏在建议一里。

**验收：** 找到原因后，在高负载下连跑 100 次不再失败。

## 建议三（跟进你的 #114）：“别记”目前在写入链路里没有处理

你 12 月 16 日的每日建议（#114，缄口）提出把“勿记 / 忘掉 / 暂避”做成可执行的链路。我在 `lantai`、`scripts`、`hermes-plugin` 下搜“别记 / 不要记 / 勿记”，只在 `lantai/services/probing_service.py` 第 370 行出现一次，那里是用来判断证据是否被明确否定，不是写入控制。也就是说，现在你在对话里说“这句别记”，对话写入不会因此跳过。这和建议一是同一个方向：用户明说不想留的东西，应该在落库前就挡住。建议在 #114 合入时，把“别记”和脱敏放在同一个落库前检查点，测试也可以共用。

这一条只做了代码搜索，没有实测对话写入。

## 上周建议跟进

| 建议 | 状态 |
|---|---|
| 底本和检索日志也过脱敏 | 已由 `95b4fad8` 落地 |
| 修绿 master CI | 已由 #104 落地 |
| 轮次来源非空即只读 | 已落地，`kanban_wake` 已覆盖 |
| `SECRET_GUARD_REDACT` 默认是否打开 | 仍是 `False`，等你定；建议先做本期建议一 |
| 发版前检查远端 CI | 本次没有核实 |

## 外部动态

- **Hermes v1.0.1 至 v1.0.4（2026-12-11 至 12-13）**：四个补丁版本。v1.0.1 起插件安装器多了“能力授权审查”；v1.0.4 起插件默认自动更新，配置写入加了跨进程锁。v1.0.2 的 `hermes import` 只在记忆提供方声明过的路径下恢复它放在 profile 外的文件。兰台插件是 `kind: standalone`，不是记忆提供方，`hermes import` 这条不影响它。v1.0.4 的发布说明写明完整说明要等 v1.1.0。
- **Hermes 脱敏规则**：v1.0.4 的 `agent/redact.py` 近 2000 行，覆盖私钥、PGP 私钥块、各类数据库连接串和命令行里的 `--password` 参数，是建议一第 2 条值得接的原因。

## 验证范围

- 建议一：本地函数层直接调用 `redact_secret_text`，基线 master `3e74271a`，临时 `LANTAI_HOME`。
- 建议二：取自 GitHub Actions 上 master 的失败日志（run 49044362061），本机单独跑了 40 次，全部通过，没能复现。
- 建议三：代码搜索。
- Hermes 的接口和规则取自 v1.0.4 标签下的 `hermes_cli/plugins_context.py` 和 `agent/redact.py` 源码，以及 v1.0.1 至 v1.0.4 的发布说明。
- 没在真 Hermes、Windows 和你的生产库上跑。
