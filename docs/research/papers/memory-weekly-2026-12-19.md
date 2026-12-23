# 兰台记忆研究周报 2026-12-19：删一个来源时，别把别的来源还撑着的记忆一起撤掉

> 本报告由 AI 助手 Maya 撰写，经小号 jiushiqingshand-dev 提交，只新增文档。
> 窗口：论文 12-13 至 12-22（本期因额度暂停，12-23 才跑完）。基线：master `3e74271a`（12-13 以后没有新提交）。

## 本周先做一件事（P0，约 1 天）

**合并、更新时把“哪些来源各自就能撑起这条记忆”写下来，删来源时按它判断。**

现在一条记忆只要有两个以上来源，删掉其中任何一个，整条记忆都会被撤回待审，哪怕另一个来源说的是同一件事。

### 实测（本地函数层，临时内存库，走 `/deletions/preview` + `/deletions/apply`，未在真 Hermes 上跑）

造两份文档 docA、docB，一条 `source_ids=[docA, docB]` 的记忆，删 docA：

| 场景 | docA | docB | 记忆正文 | 预览判定 | 删完后 |
| --- | --- | --- | --- | --- | --- |
| 同一事实，两处都说了（对照） | 我对花生过敏 | 提醒一下，我花生过敏 | 用户对花生过敏 | review_required，独立来源 [] | retracted |
| 两件事揉成一条 | 我住在荆州沙市区北京路 | 我在云栈公司上班 | 用户住在…，在云栈公司上班 | review_required | retracted，正文原样 |
| 两件事揉成一条 | 我在吃降压药 | 我每天早上跑步五公里 | 用户在吃降压药，每天早上跑步五公里 | review_required | retracted |
| 两件事揉成一条 | 下周三去协和医院复查甲状腺结节 | 下周三下午要开组会 | 上午复查…，下午开组会 | review_required | retracted |

4 条全部被撤回。对照那条：docB 自己就说了“花生过敏”，删 docA 后这条硬约束仍然没了，这就是论文说的 over-redaction（把别的来源还撑着的内容删掉）。

### 为什么

- `lantai/services/deletion_service.py` 第 222-246 行：剩下的来源只有两种情况才算“独立支撑”：出现在 `provenance.independent_source_ids` 里，或者记忆正文与来源原文**一字不差**。否则只要还有别的来源，就判 `review_required` 并撤回。
- 在 `lantai/`、`scripts/`、`hermes-plugin/` 里搜 `independent_source_ids`，除了 deletion_service 自己读它，**没有任何写入方**。
- promoter 的 merge（第 500 行）和 update（第 842 行）都会 `source_ids = set(旧 + 新证据)`，所以合并过一次的记忆都是多来源，删任何一个来源都整条撤回。

兰台的保守做法避开了 Graphiti 那种“删了来源，摘要里还留着”的泄漏，代价是误撤。只要撤回后有人看，就不会丢数据；可没人复核时，花生过敏这类约束就静悄悄地不注入了。

### 依据

[Losing Track of Sources](https://arxiv.org/abs/2612.28144)（12-17，已读全文）：在 Graphiti、Mem0、Cognee 上跑了 40 个双来源案例。

- Mem0 每条记录只记“谁写的”，删除按写入者标签走。先写入的来源被删时，共有事实丢了 28/40；后写入的来源被删时，丢了 0/40。
- 合并后的文本里看不出支撑关系：同一个判别模型，看得到来源时能认对 184/192 条事实的支撑类别，只看合并后的笔记时只认对 11/192。所以**支撑关系只能在写入时记下来**，事后从正文推不回来。
- 改成每条事实存“充分来源集合”（{{A}}、{{B}}、{{A},{B}}、{{A,B}}），删除时去掉含 A 的集合、没有集合了才删，共有事实丢失降到 0/78（原来 28/78）。剩下的问题是：一条记录里揉了需要不同处理的两件事，就还是会留下被撤回的那一半。

[AgentForgetBench](https://arxiv.org/abs/2612.33038)（12-20，已读全文）从另一边得出同样的结论：删除粒度比删除策略影响更大，粒度把过时和有效的事实捆在一起时，删一个就会误伤另一个。

### 改法

1. promoter 的 merge 分支（DEDUP 判为“同一事实复述”）和 update 分支并入新证据时，同时写 `provenance.independent_source_ids`：merge 是复述，每个证据都各自能撑起整条，全部写进去；update 只写新证据（旧值已被替换）。
2. consolidation 和把多件事揉成一条的写入，**不写** independent_source_ids，保持现在的 `review_required`。论文里正是这一类在修复后仍然泄漏。
3. 删除预览里把 `review_required` 的条目连同剩余来源原文一起给出，方便人看。

### 验收

- 用上表的对照场景加一条测试：记忆经 merge 写入后删 docA，预览判 `independently_supported`，删完 status 仍为 active。
- 三条“揉成一条”的场景仍判 `review_required`，删完为 retracted（不放松）。
- 删除 docA 和 docB 两个来源后，对照那条记忆被撤回。

## P1：更新多事实记忆时，提示词要求“只改变了的那一项”（约 1 小时，未实测）

`lantai/llm/prompts.py` 的 `PROPOSAL_SYS` 让模型给 update / merge 输出 `new_content: the proposed final content`，没有要求保留没变的事实。[AgentForgetBench](https://arxiv.org/abs/2612.33038) 在 Mem0 的 16 事实画像上测到：默认提示词连续更新三次后就开始出错，补一条“只改变了的事实，其余原样保留”的规则后，没动的事实保留率在 99% 以上，Qwen 3.5 9B 的干净更新从 70% 升到 94%。

- 改法：在 `PROPOSAL_SYS` 末尾加一条：update / merge 时只替换发生变化的事实，其余句子逐字保留，不要改写、合并或省略。
- 验收：造一条含 4 件事的记忆，连续给 3 次只改其中一件的候选，检查另外 3 件逐字还在。需要配好提取模型，这次没跑。

## P2：插件模式下，助手的回复从来不进记忆（约 1 天，读代码确认，未实测效果）

`hermes-plugin/lantai-hook/__init__.py`：`_call_dialogue` 只发 `entry["text"]`（用户这句话），`assistant_response` 只用在 use_check 里判断记忆有没有被用上。所以“你上次给我推荐的那个方案是什么”“你帮我算的那个数是多少”这类问题，兰台里根本没有可检索的内容。

[Rashomon Recall](https://arxiv.org/abs/2612.34986)（12-21，已读全文）：答案在助手回复里时，按单条消息做向量检索准确率掉到 45.5%，把“用户一句 + 助手回复”整对存下的 ICE 是 64.1%，差 18.5 分。原因是用户问题中位数 34 个词，回复 426 个词，短问题更像短问题，向量检索返回的 87.3% 都是用户自己的话。答案在用户的话里时，两者分不出高低。

- 改法：对话写通道把本轮助手回复作为同一条来源的附属文本一起送（可截断），只进检索索引，不进提取（避免把助手的猜测当成用户事实）。
- 验收：一轮里助手给出方案 X，下一场会话问“你上次推荐的方案是什么”，检索能命中那一轮。

## 上周建议跟进

12-13 以后 master 没有新提交，所以三条都还没落地：

- **P0 识别“别记住 / 忘掉”**：没做。你在 #114（缄口）里提了同方向的方案，还没合。
- **P1 /undo、/retry 残留**：没做。Hermes v1.0.6 到 v1.0.8 的说明里仍然没有 undo / retry 插件钩子。
- **P2 提取值对照原文**：没做。

## 论文（读了全文的 4 篇，读了摘要的 5 篇）

全文：

1. [Losing Track of Sources](https://arxiv.org/abs/2612.28144)（12-17）删来源时的过度保留与过度删除，见 P0。
2. [AgentForgetBench](https://arxiv.org/abs/2612.33038)（12-20）删除粒度基准；摘要压缩带来的召回损失连无损改写也修不回来；多事实编辑要显式规则，见 P1。
3. [Rashomon Recall](https://arxiv.org/abs/2612.34986)（12-21）同一个记忆系统在 LongMemEval 上落后向量检索 11.1 分，在 6 个人的真实聊天记录上领先 17.4 分；胜负主要取决于题目问的是用户的话还是助手的话，见 P2。
4. [When Does Reranking Resolve Conflicts in Conversational Memory?](https://arxiv.org/abs/2612.30091)（12-18）MemReranker-4B 和 BGE-Reranker-v2-M3 在 100 对“第二天提问”的冲突对上都是 0/100 通过，分别有 90 对和 70 对无条件偏向较晚的那条；把两条报告都送给模型，能修好很多排序错误。对兰台的提示：冲突的两条一起注入、标好日期，比让 reranker 选一条可靠，和 #118（存疑）的方向一致。

摘要：

5. [Recall Is Not Enough](https://arxiv.org/abs/2612.33143)（12-20）存了“坚果过敏”，直接问能答对，可要马卡龙食谱时不会主动用上；提出非本人对照和等长填充两种控制。
6. [T-MEM](https://arxiv.org/abs/2612.34037)（12-21）版本感知的证据检索：语义相关但已被后来更新取代的记录要降权。
7. [MUTE](https://arxiv.org/abs/2612.25873)（12-15）参数和外部记忆两条泄漏路径要一起管，只管一条另一条照样泄漏。
8. [Learning to Resist Poisoned Memories](https://arxiv.org/abs/2612.30670)（12-18）除了检索前筛查，让模型本身学会怎样对待不可信的记忆。
9. [Remember Me, But Not Like That](https://arxiv.org/abs/2612.31810)（12-19）20 人、两周 9 次会话的研究：记下来的内容准确，也可能不是用户想被记住的（误推断意图等）。

## 开源项目

- **Hermes Agent**：v1.0.6（12-16）、v1.0.7（12-18）、v1.0.8（12-20）。v1.0.8 的 shell hook 可以唤醒空闲会话，会话搜索和恢复压缩对话变快；三个版本都没有新增记忆、undo、retry 相关的插件钩子。
- **Graphiti 1.0.1**（12-17）正式版：公共 API 稳定，写入和按 UUID 读、改、删都必须带非空 `group_id`，搜索必须带 `group_ids`；升级前要把空 group 的记录迁到具名 group。
- **cognee**：v1.6.15（12-16）到 v1.6.18（12-22），四个版本。
- **MemOS Local Plugin** v2.0.22（12-19）。
- mem0（v2.2.1，9 月）、Letta（0.16.8，5 月）本窗口没有新版本。

## 评测动态

- AgentForgetBench：把删除粒度和删除策略分开测，单独报告目标删除和连带损失。
- Rashomon Recall 提出 LSREP：随着历史变长重放对话、反复问同一题，事实变化时答案键也跟着变。它建议评测时多问“助手说过什么”，并公开这类题占多少。
- QMemBench（12-20）：电商个性化场景的查询条件记忆基准（只看了标题）。

## 没做的验证

- P0 只测了删除服务这一层，记忆是直接造的，不是经过 promoter merge 写进去的；没在真 Hermes、Windows 和生产库上跑。
- P1 需要提取模型，这次没跑。P2 只读了插件代码，没测检索效果。
- X 和 Hugging Face 热榜这期没扫。

### 复现 P0

在 `tests/` 下临时放一个测试：参照 `tests/test_document_cascade.py` 的内存库 fixture，插入 docA、docB 两个 `RawDocument` 和一条 `MemoryItem(source_ids=["docA","docB"])`，对 docA 调 `/deletions/preview`，再带 `action=delete` 调 `/deletions/apply`，读回记忆的 status。
