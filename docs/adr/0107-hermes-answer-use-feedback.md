# ADR-0107: Hermes 回答采用观察与反馈接线

阶段 B2 承接研究周报 2026-11-07 P1-2。沿用注入回执、否决终态和只读轮机制，
不把“送进提示”冒充“回答采用”，也不把模型采用冒充用户接受。

`post_llm_call` 只按精确 session_id/turn_id 挂回答到既有缓冲，写出延后到
`on_session_end` 的否决过滤之后。没有轮次标识不回退末条；没有会话不建旁路
缓冲。cron、subagent 与主会话内后台通知三个回调均沿用同一只读判据。
响应单条最多 20000 字符，与用户消息共用每会话 200000 字符总预算。

新增本地可信 `use_check` 控制帧，字段与边界见
[协议 §2.7](../host-hook-protocol.md)。服务端
只观察 acked 事件中召回且确已注入的 active 记忆。统一规范化后以 jieba 词面
命中判采用迹象，排除部分通用词，英文限制词边界，数字要求逐项一致。
这是低成本、可能误判或漏判改写的观察器，不是因果证明；不使用外部模型。

选择复用 MemoryUsageFeedback 的零增量观察行，稳定 `use_` 主键区分于
显式反馈，不加新表或列。观察的 `used` 独立于 RetrievalEvent.used_ids
（历史注入回执），不修改 use_count/helpful_count/importance。回答原文不落库，
只保留来源会话。单事务 INSERT ON CONFLICT DO NOTHING 保证重放不重复观察。
考功批量报告增加独立的 `answer_use` 列表，逐记忆汇总 `observed_count` 与
`used_signal`；只统计本轮有权考评的记忆，不进入评定因子和升降分计算。
回答预算不足时仅截短回答，绝不为保存回答淘汰原消息和否决凭据。

可信调用方可额外提供逐条明确 helped/user_accepted 布尔反馈，未知标记不猜。
首次观察之后才走既有 record_feedback_entry；无明确标记不调用打分。
省略字段继续为 None；失败记录仅由明确 False 或既有高幻觉风险触发。
沿用此前 user_accepted-only 的计分规则，本阶段不重定义历史打分。
观察提交与明确反馈之间若进程中断，可能漏一次明确反馈；选择宁 miss，
不以重试重复扣分补偿。未新增公开 REST/MCP 写接口或替换底座。

验收覆盖真实钩子、传输帧归一化、真实 SQLite 反馈与注入计数；外部对话提取
可替代，归因、否决过滤、反馈计算不 mock。不宣称已在 Hermes 界面部署验证。

## 验证记录

本分支起点 `243eb5ed`，解释器 `D:/DevEnvs/lantai-lifecycle-wp1/Scripts/python.exe`
（Python 3.14.7、pytest 9.1.1、SQLModel 0.0.50）。各次测试使用独立 ASCII
临时目录与合成 SQLite，不访问宿主记忆库。

先红后绿的切片：缺少 post 回调；明确反馈未接线与 helped-only 错造失败；
长回答/英文边界/数字归因；回答预算挤掉否决凭据；考功报告缺观察汇总。
每个切片均先实际运行失败测试，再实现并回归。两路独立审查发现的预算与
报表缺项均已修复，复查无剩余重大问题。

最终指定验收（五个要求文件 + `tests/test_hermes_post_llm_feedback.py`）：
`174 passed`，退出码 0。扩展回归覆盖协议、原回执、超时回收、会话删除、
并发计数和反馈幂等：`468 passed`，退出码 0。考功四组专项：`17 passed`，
退出码 0。上述为重叠测试组，不将计数相加宣称独立覆盖；未运行全仓测试。
`ruff check .`、`ruff format --check .`（1145 文件）及 `git diff --check` 全通过。
仅本工作区本地提交，不推送、不打标签、不部署。
