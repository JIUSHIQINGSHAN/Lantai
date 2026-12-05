# ADR-0103: LightMem 两阶段检索——有界查询计划、2K 候选池与单次精排

**日期**: 2026-12-02\
**状态**: Accepted\
**关联**: [ADR-0008](0008-fts5-parallel-recall.md)、[ADR-0035](0035-graph-association-retriever.md)、[ADR-0048](0048-genglou-bitemporal-event-time.md)、[ADR-0058](0058-tongpao-multi-agent-memory-federation.md)、[ADR-0076](0076-shiyi-main-pipeline-zero-recall-adaptive-remediation.md)、[ADR-0101](0101-lifecycle-entry-visibility.md)、[ADR-0104](0104-search-namespace-visibility-contract.md)

## 背景

主检索 `hybrid_search` 长期使用单条原始查询、单次意图分类和按意图放大的候选抓取；图联想 `graph_augmented_search` 与普通检索分属两条路径，图邻居的归属检查只覆盖部分主检索 scope。评测也缺少“候选池召回”和“精排后精确率/召回率”的分离指标，无法判断多查询改写是否真正补回了候选。

## 决策

1. **默认关闭、单次有界规划**：`LIGHTMEM_SEARCH_ENABLED` 默认 `False`。开启后最多一次 `chat_json` 查询计划调用，生成不超过 `LIGHTMEM_MAX_HYPOTHESES` 条去重假设；原查询始终保留。无效 JSON、异常意图类型、超时或空结果一律整体退回原查询，不修补、不猜时间、不收紧调用方显式时间过滤。
2. **共享候选池**：每条假设走现有向量、BM25、FTS 通道，复用同一 `principal`、`domain`、`lanes`、`memory_types`、`shared_scope` 与时态参数；按 memory ID 合并并保留最高分，最终候选池严格不超过 `2 * top_k`。嵌入按假设批量一次完成，避免模型调用数随假设数线性增长。
3. **单次精排与兼容收尾**：只调用一次现有远程 reranker，输入原始查询与合并后的候选池，输出不超过 `top_k`。精排结果按 memory ID 去重后，复用既有 `_apply_supersedes_order` 保证新事实压过被取代事实，并在最终结果上挂载原有原子事实。
4. **图扩展默认关闭、先过滤后入池**：`LIGHTMEM_GRAPH_ENABLED` 默认 `False`。开启后 `one_hop_neighbor_ids` 只取一跳邻居 ID，不返回正文、不展开二跳、不信任图助手内容；邻居 ID 必须经 `_load_scoped_items` 按主检索同一套 user/tenant/agent/domain/lane/shared-scope/status/时间过滤重新加载后才可评分。跨用户边由 `_edge_scope` 拦截，图候选与查询候选共用同一个 `2 * top_k` 上限。
5. **评测口径分离**：固定金标同时报告候选 `Recall@2K` 与最终 `Precision@K`、`Recall@K`，并记录延迟、规划/嵌入/精排调用次数。确定性本地替身只证明编排与过滤正确，不对外宣称远程模型语义质量提升。

## 后果

- 开关关闭时旧链路逐位保持不变；开启后多一次有界规划调用，但候选池大小和精排次数有硬上限。
- 图扩展不会把跨租户、跨 Agent、跨域、跨泳道、跨共享域或时效不符的邻居直接送入排序；代价是图候选仍可能被随后主检索过滤掉（宁 miss 不脏写）。
- 不新增存储字段、不改变 REST/MCP 响应形状、不生成摘要、不引入本地 SLM 或新付费 provider。
- 固定金标对本地确定性替身显示候选召回与最终指标上升；该结果只作回归证据，真实模型效果需另用获批的无现金端点复测。

## 备选方案

- 对每条假设递归调用 `hybrid_search`：否决。会各自精排、无法形成共享 2K 候选池，调用数也不可控。
- 直接把 `expand_graph_associations` 的正文并入排序：否决。该路径不覆盖主检索的全部 scope 与时态条件，存在跨归属泄漏面。
- 引入本地 SLM 做改写或摘要：本轮否决。增加依赖与运行时成本，且改变既有结果契约。
