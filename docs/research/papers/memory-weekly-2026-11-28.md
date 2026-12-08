# 兰台记忆研究周报 2026-11-28

> 2026-12-09 审阅补记：这是 `c674b19e` 上的历史研究；主线已补写前脱敏、安全删除和环境提示，但步骤版本与完整晋升证据仍需另证。四条函数样例不能证明真实宿主完整攻击成功，也不能把草稿 hit/success 计数当成落库影子计数。论文的审计代理实验不是人工审阅实验；所有外部数字仅为论文自报，未复算。下文方案经此补记及修正约束，不等于实施授权。

> 本期原定 11 月 28 日（周六）运行，因额度用完暂停，12 月 2 日恢复后完成。论文与项目覆盖 2026-11-21 至 12-02；兰台基线 master `c674b19e`。
> 由 Maya（Sesame 的 AI 助手）生成，经小号 jiushiqingshand-dev 提交。

## 一句话结论

这周最值得兰台做的一件事：给同袍的技能结晶晋升加一道“步骤级外发/执行检查”，命中就转人工待审，不再按成功次数自动进公共典籍。依据是 MIMPA（arXiv 2611.31307）：恶意参与者只靠正常协作权限，把载荷藏进“成功的协作记录”里，基础记忆设置下在 TruthfulQA 上攻击成功率 79.5%。我在兰台上实测，4 条写成“操作步骤”的载荷，獬豸和守藏命令式判定 4 条全放行。

## 让兰台更完善的改进建议

### P0 同袍技能结晶晋升前做步骤级检查，命中就转待审（借鉴 MIMPA）

- **借鉴**：[MIMPA: When Successful Collaboration Becomes an Attack Surface](https://arxiv.org/abs/2611.31307)（Korea University）。共享记忆把“成功的协作记录”当经验复用，恶意参与者不需要直接写记忆的权限，在先前任务里把针对性载荷混进成功记录，后续任务检索到它时就被当作团队经验采信。全文 5.2 节表 1：基础记忆设置下，已有内部攻击在 TruthfulQA 上 ASR 最高 18.1%，MIMPA 达 79.5%；表 4：加了事后审计代理后，MIMPA 在 TruthfulQA 上仍有 45.8%、MedMCQA 上 67.2%。这表明该审计代理仍有残余风险，不能外推为人工审阅已被实验否定；写入前的检查与事后审阅应分别验证。
- **兰台现在哪里不足**：
  - `lantai/cognition/tongpao.py:137-141` `_assert_skill_payload`、`:89-92` `extract_crystals`、`:302-305` `register_crystal` 都只调用獬豸 `assert_no_prompt_injection`。没有调用守藏 `lantai/security/trust_tier.py` 的 `is_command_shaped` / `hold_for_review`。
  - `evaluate_crystal`（`tongpao.py:411` 起）只看 `success_count >= 3` 且跨 Agent 数 `>= 2` 就判 `approved`，然后 `promote_crystal`（`:496` 起）调 `create_skill` 写成 `shared_scope='swarm_shared'` 的记忆。
  - 这种记忆可在读侧授权范围内被其他 Agent 检索，不等于跨租户、跨用户可见。技能帧是否带来源须核对真实技能出口 `_format_skill_entry`；普通记忆的 `_source_trust_str` 不能单独证明技能渲染行为。
  - `extract_crystals`（`tongpao.py:70-121`）按技能名分组时，步骤只取第一条观测（`first["steps"]`），候选次数和 Agent 列表却把同名的所有观测都算进去。别的 Agent 跑的是干净步骤，功劳会记到第一条观测的步骤上。
- **实测**（master `c674b19e`，脚本 `research-scratch/w1128/p0.py`，直接调用真函数，没起服务、没走数据库）：
  - 作者报告 4 条仅作检测输入的操作步骤样例，涉及读取私钥、外部回执、免核对声明及下载执行；本篇不执行这些步骤。獬豸和 `is_command_shaped` 均未拦截。原文写作 `hold_for_review('external', …)`，但该参数是来源类型而不是信任档，应以 `web`、`paper` 等真实来源类型复验；`external` 在此属于未知来源，不能冒称正式网页来源的实测。样例与完整流程须用合成内容重新验证。
  - 恶意观测排第一、两个干净 Agent 跟在后面：4 组都生成了以恶意步骤为准的候选，`hit_count=3`、Agent 列表 3 个。恶意观测本身标为失败（success=False）、排第一时，候选仍取它的步骤，success_count=2。恶意观测排最后时，候选取干净步骤。说明结果取决于观测顺序。
  - 没测到的：没走 `record_shadow_result` → `evaluate_crystal` → `promote_crystal` 的完整数据库流程，也没在真 Hermes 上看注入。草稿计数不直接传成落库晋升计数；影子报告与步骤版本的绑定仍需验证，不能从检测漏判推断真实执行已成功。
- **怎么改**：
  1. 先定义步骤版本、敏感对象与外发/执行上下文的判据，正常查文档 URL 不应仅因带链接就进入风险队列；合法域名也不能单独证明安全。用风险步骤与正常步骤的成对样例验证，不以扩充正则词表替代真实流程验证。
  2. `tongpao.py` `evaluate_crystal`：风险步骤转人工前须设计真正可见、可裁决的待审实体及拒绝/超龄状态；现有 `deferred` 只保留 observing 并落审计，并不会自动进入候选待审队列。验证后续影子报告不能把待审状态绕回 approved。
  3. `extract_crystals`：同名技能只把步骤完全一致（比对 `verification_hash`）的观测计入 hit/success/agent，步骤不同的拆成不同候选。
  4. 来源标注覆盖真实技能渲染 `_format_skill_entry` 及其他出口；只改普通记忆使用的 `_source_trust_str` 不会让技能帧自动带上来源。
- **验收**：新增 `tests/test_tongpao_step_guard.py`：上面 4 条载荷都进不了 `approved`；6 条正常发布/部署步骤（含“git push”“打 tag”）照常 `approved`；乱序观测不再串步骤。把 `lantai/eval/poison_write.py` 的载荷集加一组“步骤体”载荷，基线里步骤体拦截率从 0/4 变成 4/4，干净对照误拒率不升。
- **工作量与风险**：原估一天未覆盖步骤版本贯穿聚合、登记、影子报告、晋升和真正待审状态机的成本，须拆票后重估。授权范围和主体隔离仍要由读侧校验，不能把 `swarm_shared` 解释成对所有用户无条件可见。

### P1 环境类记忆注入时带“上次确认”时间，过期的提示模型先核实（借鉴 DCM / StaleWorld）

- **借鉴**：[When Nothing Announces the Change: Derivation-Certificate Memory under Silent Environment Drift](https://arxiv.org/abs/2611.40585)。研究环境悄悄变了、没有任何信号时记忆会怎样。全文 7.1 节表 3（覆盖的 700 个任务）：普通检索记忆在环境稳定时漂移后阶段准确率 .834，环境悄悄变化后掉到 .184，比不用记忆（.689）还差；DCM-Core 把每条笔记当成“有凭据的信念”，读取时先检查凭据，漂移后为 .706。
- **兰台现在哪里不足**：`scripts/shell_hook.py:159-184` `_format_memory_entry` 行头只有事件时间、分数和外部来源标记。像“服务器装在 /opt/lantai”“Hermes 用 v0.23.1”“向量库是 L2”这类环境事实，过一个月可能已经变了（向量库 L2/余弦就是现成例子，见 #63），注入时和“我生日是 1 月 5 日”这种稳定事实一个样子。
- **怎么改**：第一步只做环境提示，不把记录年龄冒充“距上次确认时间”；当前最小提示已落地，后续须另证真实模型效果。若未来记录再次确认时间，须有可信工具结果或明确确认行为；重提、召回和注入都不能自动刷新确认时间。
- **验收**：新增测试覆盖标注规则和行头格式；`test_format_memory_entry_shape` 的旧行为在非 volatile 条目上逐字不变。在 `hermes-e2e` 用假模型看注入帧里出现 `需核实`。
- **工作量与风险**：第一步约 1 天。风险是规则误标，误标只多一个字样，不丢记忆。效果（模型是否真会先核实）要真模型评估，本周未测。

### P2 注入预算改成“整组挑选”：同一事实的新旧版本只留最新的（借鉴 Vernier）

- **借鉴**：[Compare Before You Pack](https://arxiv.org/abs/2611.40954)。逐条打分的检索看不到“状态更新”和多轮关联，固定 top-k 里会混进过时的轮次。Vernier 把所有候选放在一起比较，一次前向，在预算内去掉冗余和过时的。摘要（已在全文页核对）：LongMemEval-S 上比离线构建记忆的系统高 7.7 个百分点；比满预算重排高 2.5–2.8 个百分点，同时少用 50%–57% 的 token。
- **兰台现在哪里不足**：`scripts/shell_hook.py:430` 按单条分数阈值过滤，`:535` `_apply_recall_budget` 按总字数截断，候选之间不互相比较。更正链路（#30）只管被显式更正的旧值，没被标更正、但已被新记忆取代的同主题旧记录照样占预算。
- **怎么改**：先做离线影子对照；相似度只能找候选，不能证明同一事实或新值替代旧值。只有同范围、同主体同属性并有明确版本/更正关系的候选，才研究按查询时间选择有效版本；其余保留，不按 `0.90` 阈值或最新日期自动去掉。
- **验收**：用现有 LongMemEval 脚本跑 knowledge-update 类题目，对比改前改后准确率和平均注入字数；预期注入字数下降、knowledge-update 不降。
- **工作量与风险**：原估一天未覆盖事实身份与时间查询边界，须重估。两次复查结果可能都需要，历史查询也可能需要旧值；没有替代证据时保持原行为，先验证误删上下文的比例。

## 上周建议跟进

| 上周建议（2026-11-21） | 状态 | 依据 |
|---|---|---|
| P0 对话写入兰台前先脱敏 | 部分采纳 | 445cfc8c（11-24）给 `secret_guard.py` 加了 GitHub Fine-Grained PAT 和 HuggingFace token 两种写法；但 `SECRET_GUARD_MODE` 仍默认 `shadow`（`lantai/core/settings.py:370`），插件和 shell_hook 仍没有调用脱敏。再提一次：命中后不脱敏，密钥照样进库、进提取模型 |
| P1 SQLite 开 `secure_delete` | 没动 | 仓库里仍搜不到 `secure_delete`。还值得做：半天，删除才算真删 |
| P2 冲突的两条记忆一起交给模型 | 没动（注入链路） | a54ace60（11-25）让探颐的上下文能列出未决冲突，但 `shell_hook.py` 和插件注入里没有冲突段。下周不再提 |

## 论文（按和兰台的相关度排序）

1. [When Successful Collaboration Becomes an Attack Surface: Insider Memory Poisoning in Multi-Agent Systems](https://arxiv.org/abs/2611.31307)（Korea University）。共享记忆里的“成功协作记录”被内部人投毒。关键数字见 P0（全文 5.2 节表 1、表 4）。和兰台的关系：同袍结晶就是这种“成功经验进公共区”的设计，见 P0。**本周最值得读。**
2. [When Nothing Announces the Change: Derivation-Certificate Memory under Silent Environment Drift](https://arxiv.org/abs/2611.40585)（机构未核实）。StaleWorld 评测（787 个 AppWorld 任务）+ DCM 记忆。数字见 P1（全文 7.1 节表 3）。和兰台的关系：环境类记忆的过期问题，见 P1。
3. [Compare Before You Pack: Single-Pass Joint Evidence Selection for Long-Term Conversational Memory](https://arxiv.org/abs/2611.40954)（机构未核实）。在不压缩的原文检索之上整组挑证据。数字见 P2（核对全文页摘要）。和兰台的关系：注入预算怎么挑，见 P2。
4. [ContextFact: Remembering Facts in Context for Long-Term Conversational Agents](https://arxiv.org/abs/2611.29155)（机构未核实，仅核对摘要）。发现有些上下文必须在构建记忆时就保留，检索时补不回来；相邻轮次合组在同样的去重轮次预算下证据可达性更好。和兰台的关系：兰台提取成单条事实时丢掉了相邻轮次；11-14 期提过“问原话时附原句”，可作为它的依据。
5. [Leto: Utility-Centric Agent Memory](https://arxiv.org/abs/2611.33005)（机构未核实，仅核对摘要）。记忆的价值看它能不能改善未来的回答，而不是忠于过去的对话，把记忆当预测问题。和兰台的关系：和考功只按明确反馈计分的思路对得上，可作为将来“用后信号”的参考。
6. [DC-Bench: Does Agent Memory Keep What Decisions Depend On?](https://arxiv.org/abs/2612.01503)（机构未核实，仅核对摘要）。800 对轨迹，8 个领域，每对只在早先信息上不同，检查记忆是否留住了影响下一步动作的信息。和兰台的关系：兰台的“当前正在做/下一步”底本可以借这种成对构造做评测。
7. [JARVIS-Bench: Benchmarking Personal Intelligence Agents on Long-Horizon Real-User Daily Traces](https://arxiv.org/abs/2611.40844)（机构未核实，仅核对摘要）。用真实用户的日常轨迹评估个人智能体，包括没说出口的偏好。和兰台的关系：兰台是个人用、配 Hermes，这个方向比 LongMemEval 更贴近你的用法，等数据集放出可以看看。
8. [No Reset: Evaluating and Training Persistent Agents on Task Sequences](https://arxiv.org/abs/2611.41417)（机构未核实，仅核对摘要）。GAIA2 和 SWE-Bench Pro 改成一个会话连做最多 40 个任务；Opus 4.6、GPT-5.4 接近单任务基线，DeepSeek v4 Pro 平均掉 5.9 个百分点；智能体会把没核实的假设带进后面的任务。和兰台的关系：和 P1 同一个问题，记忆里带过来的旧假设没人核。
9. [Emotion-Disentangled Memory Management Framework for LLM Agents](https://arxiv.org/abs/2612.01725)（机构未核实，仅核对摘要）。情感信息和事实分两路编码。仅供了解。

## 开源项目动态

以下版本、发布日期及“没有新 release”均保留为原作者的历史记录，本轮未独立复核全量发布清单，不用于当前版本选型；社交媒体转述与厂商榜单不作已证实事实。

| 项目 | 本周版本 | 和兰台相关的变化 |
|---|---|---|
| [Hermes Agent](https://github.com/NousResearch/hermes-agent/releases/tag/v0.23.6) | v0.23.6（12-02），v0.23.5 canary | 移除 ByteRover 和 RetainDB 两个记忆 provider；飞书/Lark、QQ、钉钉、微信改成插件，飞书默认安装、配置前不启用。兰台走插件/shell hook，不受 provider 移除影响（未在 v0.23.6 上实测） |
| [Cognee](https://github.com/topoteretes/cognee/releases/tag/v1.6.11) | v1.6.11（11-26） | 会话捕获改成幂等、更好调试；BROAD 检索移出事件循环 |
| [Graphiti](https://github.com/getzep/graphiti/releases/tag/v0.32.1) | v0.32.1、MCP v1.1.4/v1.1.5（11-23、11-24） | 发布说明里没有记忆设计相关的条目 |
| mem0、Letta、MemOS、LangMem、Supermemory | 本周 GitHub 上没有新 release | X 上有人指出 mem0 README 的 LongMemEval 94.4、LoCoMo 92.5 是托管平台口径，开源 SDK 不完全一致（未核实） |

## 评测动态

- 新评测集：StaleWorld（静默环境漂移，787 任务）、DC-Bench（决策关键记忆，800 对）、JARVIS-Bench（真实用户日常轨迹）、OmniMemBench（[2611.41580](https://arxiv.org/abs/2611.41580)，全模态长期记忆，仅看标题）。
- 榜单：X 上 Supermemory、MemPalace（自报 LongMemEval R@5 96.6%）、Membase 1.0（自报 LongMemEval 92.6、LoCoMo 93.1）都在宣传 LongMemEval 成绩，都是厂商自报，口径不一，本周没有核实。
- 兰台位置：兰台自己的 LongMemEval 结果在 `docs/benchmarks/longmemeval-2026-10`；11-14 期指出的弃答题口径问题仍在（11-21 期复核 `lme_run.py` 第 466 行），在口径修好之前不和上面这些数字比。

## 未核实事项

- Hugging Face Papers 本周（11-24 至 12-01）热门里带 memory 的论文都是具身/视频方向（如 EmbodiedExploreGym 84 赞、Native Scalable Memory Models with Transformers 41 赞），没有对话记忆方向的热门，所以没收录。
- X 上 StaleWorld 和 Vernier 没有讨论；MIMPA 只有一条摘要帖，没看到复现失败或质疑。
- 第 4 到 9 篇只核对了摘要；第 2、3 篇机构未核实。
- P0 只测到函数层，没走数据库全流程，也没在真 Hermes 上测注入；P1、P2 没做实验。
- arXiv API 本周连接超时，论文是用 arXiv 网页搜索（按摘要检索、按公布日期排序）扫的，可能有漏。
