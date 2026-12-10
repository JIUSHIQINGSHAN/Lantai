"""遗忘质量自测 CLI：跑中文评测集 → 打印指标 + 落盘报告。

用法：
    python scripts/run_forgetting_quality.py              # 真实检索（LLM 意图 + embedding）
    python scripts/run_forgetting_quality.py --intent rule  # 跳过 LLM 意图分类（快速）
    python scripts/run_forgetting_quality.py --top-k 10
    python scripts/run_forgetting_quality.py --check      # 门禁：离线临时库 + 断言指标门槛（CI/发布用）
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 票 30 A2：报告面 stdout 钉 UTF-8——cp936 宿主 print GBK 外字符（emoji/U+2028/罕用字）直接崩
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from lantai.eval.chinese_memory_cases import build_chinese_dataset  # noqa: E402
from lantai.eval.forgetting_quality import evaluate_forgetting_quality  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_OUT = _REPO_ROOT / "docs" / "memory-quality"

_METRIC_LABELS = {
    "stale_hit_rate": "陈旧记忆残留率（越低越好）",
    "typo_recall_rate": "中文错别字容错命中率（越高越好）",
    "typo_mid_recall_rate": "词中错字命中率（BM25 3-gram 滑窗，票06 起设确定性门）",
    "paraphrase_recall_rate": "同义改写召回率（词面重叠型；完全改写归向量层）",
    "fresh_recall_rate": "对照组召回率（管道自检，应≈1）",
    "temporal_order_accuracy": "时效排序正确率（未生效过滤/过期降权）",
    "superseded_order_accuracy": "被取代记忆排序正确率（新值在前）",
    "superseded_residual_rate": "被取代记忆残留率（越低越好）",
}


def _make_search(intent_mode: str, top_k: int):
    from lantai.retrieval.hybrid import hybrid_search

    if intent_mode == "rule":
        from unittest.mock import patch

        from lantai.core.settings import settings as s

        patch(
            "lantai.retrieval.hybrid.classify_intent",
            return_value={
                "intent": s.DEFAULT_INTENT,
                "candidate_n": s.INTENT_CANDIDATE_SIZES.get(s.DEFAULT_INTENT, 10),
            },
        ).start()

    def search(query, **kw):
        kw.setdefault("top_k", top_k)
        kw.setdefault("use_rerank", False)
        return hybrid_search(query, **kw)

    return search


def render_report(result: dict) -> str:
    metrics = result.get("metrics", {})
    answer = result.get("answer") or {}
    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    lines = [
        f"# 遗忘质量自测报告 — {result.get('dataset', '')}",
        "",
        f"> 生成时间：{now_str}",
        "",
        "## 召回层指标",
        "",
        "| 指标 | 值 | 说明 |",
        "|---|---|---|",
    ]
    for k, label in _METRIC_LABELS.items():
        lines.append(f"| {k} | {metrics.get(k, 0.0)} | {label} |")
    if answer:
        lines += [
            "",
            "## 回答层指标（要点命中率，与召回层分开计分）",
            "",
            f"- overall_hit_rate: {answer.get('overall_hit_rate')}",
            f"- scored_queries: {answer.get('scored_queries')}",
        ]
        for cat, stat in (answer.get("by_category") or {}).items():
            lines.append(
                f"- {cat}: {stat.get('hit_rate')}（{stat.get('hit_points')}/{stat.get('points')}）"
            )
    lines += ["", "## 逐条明细", ""]
    for q in result.get("per_query", []):
        ans = q.get("answer")
        ans_txt = f" answer={ans['hit_points']}/{ans['points']}" if ans else ""
        lines.append(
            f"- [{q['category']}] `{q['query']}` → "
            f"命中={bool(q['result_ids'])} ids={q['result_ids'][:5]}{ans_txt}"
        )
    lines.append("")
    lines.append(
        "> 注：陈旧/残留/词中错字/改写类指标为诚实测量，可能暴露检索层真实缺口，"
        "修复遵循「宁 miss 不脏写」由人工闸门裁决，不自动改写。"
    )
    if "repeat_summary" in result:
        lines += [
            "",
            "重复评测（各次独立种子清理）：",
            json.dumps(result["repeat_summary"], ensure_ascii=False, indent=2),
        ]
        for index, run in enumerate(result.get("repeat_runs", []), start=1):
            lines += [
                "",
                f"### 第 {index} 次评测",
                "",
                "```json",
                json.dumps(run, ensure_ascii=False, indent=2),
                "```",
            ]
    return "\n".join(lines)


def render_json(result: dict) -> str:
    output = result["metrics"]
    if "repeat_runs" in result:
        output = {
            **output,
            "repeat_runs": result["repeat_runs"],
            "repeat_summary": result["repeat_summary"],
        }
    return json.dumps(output, ensure_ascii=False, indent=2)


def main() -> int:
    ap = argparse.ArgumentParser(description="兰台记忆 遗忘质量自测")
    ap.add_argument(
        "--intent",
        choices=["llm", "rule"],
        default="llm",
        help="意图分类方式：llm=真实API（慢），rule=规则fallback（快速评估）",
    )
    ap.add_argument("--top-k", type=int, default=5)
    ap.add_argument("--out", default=None, help="报告输出目录（默认 docs/memory-quality）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON 指标")
    ap.add_argument(
        "--check",
        action="store_true",
        help="门禁模式：离线临时库跑评测并断言指标门槛（FAIL 退出码 1）",
    )
    ap.add_argument(
        "--judge",
        choices=["rule", "llm", "off"],
        default="rule",
        help="回答层判官：rule=确定性要点命中（离线），llm=LLM 判官（需 API），off=不计",
    )
    ap.add_argument("--repeats", type=int, default=1)
    args = ap.parse_args()
    if args.repeats < 1:
        ap.error("--repeats must be positive")

    dataset = build_chinese_dataset()

    if args.check:
        from lantai.eval.offline import GATES, check_gates, run_offline_eval

        if args.judge == "llm":
            print(
                "NOTE: --check 为离线确定性门禁，回答层判官降级为 rule（LLM 判官请用非 check 模式）",
                file=sys.stderr,
            )
        result = run_offline_eval(
            dataset,
            top_k=args.top_k,
            judge="rule" if args.judge != "off" else "off",
            repeats=args.repeats,
        )
        ok, actual = check_gates(result)
        if args.json and args.repeats > 1:
            print(render_json(result))
        else:
            print(render_report(result))
            print("\n## 门禁判定（FTS 兜底最严格基准）")
            for k, v in actual.items():
                mark = "PASS" if v == GATES[k] else "FAIL"
                print(f"- [{mark}] {k} = {v}（门槛 {GATES[k]}）")
            print("\n门禁结果: " + ("PASS" if ok else "FAIL"))
        return 0 if ok else 1

    search = _make_search(args.intent, args.top_k)
    from lantai.eval.intervals import summarize_repeats

    runs = [
        evaluate_forgetting_quality(dataset, search=search, top_k=args.top_k, judge=args.judge)
        for _ in range(args.repeats)
    ]
    result = runs[0]
    if args.repeats > 1:
        result = {
            **result,
            "repeat_runs": runs,
            "repeat_summary": {
                key: summarize_repeats([run["metrics"][key] for run in runs])
                for key, value in result["metrics"].items()
                if type(value) in (float, int)
                and all(type(run["metrics"].get(key)) in (float, int) for run in runs)
            },
        }

    if args.json:
        print(render_json(result))
        return 0

    report = render_report(result)
    out_dir = Path(args.out) if args.out else _DEFAULT_OUT
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{datetime.now().astimezone().date().isoformat()}.md"
    # 先落盘后 print（票 30 A2 最疼一处）：print 在前时，stdout 臂一旦崩（编码/管道）
    # 报告文件整体不落——报告是评测唯一持久产物，必须先于一切控制台输出落盘。
    path.write_text(report, encoding="utf-8")
    print(report)
    print(f"\n报告已写入: {path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
