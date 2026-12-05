"""Small fixed relevance set for comparing the two search paths.

The IDs are deliberately stable fixture IDs, not live database identifiers. An
offline evaluator seeds records with these IDs before invoking ``hybrid_search``.
"""

from __future__ import annotations


def build_lightmem_search_cases() -> dict:
    """Return manually judged cases used by the LightMem search comparison."""
    return {
        "name": "lightmem-search-v1",
        "top_k": 3,
        "memories": [
            {
                "id": "lm_hypothesis_recall",
                "content": "查询改写可生成多个假设查询，以覆盖用户对同一记忆的不同表达。",
                "lane": "fact",
            },
            {
                "id": "lm_identifier",
                "content": "错误码 E-042 表示向量服务连接超时，应回退到关键词检索。",
                "lane": "fact",
            },
            {
                "id": "lm_temporal_old",
                "content": "截至 2025-12-31，检索超时配置为 2 秒。",
                "lane": "fact",
                "valid_to": "2026-01-01T00:00:00+00:00",
            },
            {
                "id": "lm_temporal_current",
                "content": "从 2026-01-01 起，检索超时配置为 3 秒。",
                "lane": "fact",
                "valid_from": "2026-01-01T00:00:00+00:00",
            },
            {
                "id": "lm_candidate_cap",
                "content": "两阶段检索将去重后的候选池限制为 2 倍 top_k，再精排到 top_k。",
                "lane": "rule",
            },
            {
                "id": "lm_distractor_timeout",
                "content": "网络请求超时配置为 30 秒。",
                "lane": "fact",
            },
            {
                "id": "lm_graph_seed",
                "content": "版本回滚前核对流程记录。",
                "lane": "fact",
            },
            {
                "id": "lm_graph_linked",
                "content": "蓝绿切换检查单。",
                "lane": "fact",
            },
        ],
        "edges": [
            {
                "id": "lm_edge_graph_linked",
                "source": "lm_graph_seed",
                "target": "lm_graph_linked",
                "relation": "supports",
                "confidence": 0.9,
            }
        ],
        "cases": [
            {
                "id": "paraphrase",
                "query": "如何让记忆检索支持多种说法？",
                "gold_ids": ["lm_hypothesis_recall"],
                "stratum": "paraphrase",
            },
            {
                "id": "identifier",
                "query": "检索错误码 E-042 的处理记录",
                "gold_ids": ["lm_identifier"],
                "stratum": "exact_identifier",
            },
            {
                "id": "temporal",
                "query": "截至 2025-12-31 的检索超时配置是什么？",
                "as_of": "2025-12-31T12:00:00+00:00",
                "gold_ids": ["lm_temporal_old"],
                "stratum": "temporal",
            },
            {
                "id": "distractor",
                "query": "当前检索链路如何限制候选数量？",
                "gold_ids": ["lm_candidate_cap"],
                "stratum": "distractor_control",
            },
            {
                "id": "graph_hop",
                "query": "版本回滚前要核对什么？",
                "gold_ids": ["lm_graph_linked"],
                "stratum": "graph_linked",
            },
        ],
    }
