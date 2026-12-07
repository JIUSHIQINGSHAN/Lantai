"""Offline paired L1 runner. Each world runs in a fresh interpreter and data root.

Run with python -m lantai.eval.paired. No EvalRun/production database writes.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from lantai.eval.paired_cases import build_pair_cases
from lantai.eval.paired_metrics import compute_pair_metrics, normalize_frame

_ROOT = Path(__file__).resolve().parents[2]


def grade_evidence(case: dict, side: str, evidence: list[str]) -> bool:
    """Require the declared target-slot evidence exactly, including history status.

    Unrelated evidence can appear, but no extra/negated/opposite target claim may
    remain. Empty evidence can be correct after a successful retraction.
    """
    target = [s for s in evidence if case["entity"] in s and case["slot"] in s]
    return normalize_frame(target) == normalize_frame(case[f"expect_{side}"])


def run_world(case: dict, side: str, *, timeout: float = 90) -> dict:
    """Execute one isolated world; failures are visible missing observations."""
    # ASCII temp paths are required by Windows native HNSW. Nothing is persisted
    # to a caller's database; the subprocess exits before this directory is freed.
    with tempfile.TemporaryDirectory(prefix="lantai-paired-") as tmp:
        root = Path(tmp)
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "SYSTEMDRIVE"}
        }
        env.update(
            PYTHONIOENCODING="utf-8",
            PYTHONUTF8="1",
            PYTHONHASHSEED="0",
            LANTAI_HOME=str(root),
            HOME=str(root),
            USERPROFILE=str(root),
            LOCALAPPDATA=str(root / "cache"),
            APPDATA=str(root / "config"),
            DATABASE_URL="sqlite:///:memory:",
            CHROMADB_PATH=str(root / "chroma"),
            LANTAI_INTENT_OFF="1",
            LANTAI_RUN_SCHEDULER="false",
            OPENAI_API_KEY="",
            RERANKER_API_KEY="",
        )
        try:
            completed = subprocess.run(
                [sys.executable, "-m", "lantai.eval.paired_world", str(root)],
                cwd=_ROOT,
                env=env,
                input=json.dumps({"case": case, "side": side}, ensure_ascii=False),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout,
                check=False,
            )
            result_file = root / "result.json"
            if completed.returncode or not result_file.is_file():
                return {
                    "evidence": None,
                    "error": f"worker exit {completed.returncode}: {completed.stderr[-2000:]}",
                }
            return json.loads(result_file.read_text(encoding="utf-8"))
        except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
            return {"evidence": None, "error": f"{type(exc).__name__}: {exc}"}


def run_paired_eval(cases: list[dict] | None = None) -> dict:
    """Report each pair, type, missing side and three deliberately naive controls."""
    cases = build_pair_cases() if cases is None else cases
    pairs = []
    controls = {name: [] for name in ("default_frame", "latest_record", "most_important")}
    for case in cases:
        row = {"id": case["id"], "change_type": case["change_type"], "view": case["view"]}
        for side in ("a", "b"):
            world = run_world(case, side)
            if world.get("evidence") is not None and not world.get("error"):
                world["correct"] = grade_evidence(case, side, world["evidence"])
            row[side] = world
        pairs.append(row)
        for name, rows in controls.items():
            control = {}
            for side in ("a", "b"):
                world = row[side]
                if world.get("evidence") is None or world.get("error"):
                    control[side] = {"evidence": None, "error": world.get("error", "missing")}
                    continue
                evidence = (
                    case["default_evidence"] if name == "default_frame" else world["controls"][name]
                )
                control[side] = {
                    "evidence": evidence,
                    "correct": grade_evidence(case, side, evidence),
                }
            rows.append(control)
    return {
        "level": "L1 rendered evidence only",
        "configuration": {
            "memory_types": ["verbatim"],
            "top_k": 5,
            "embedding": "deterministic sha256 3-gram, 512 dimensions",
            "rerank": False,
            "intent": "existing rule fallback",
            "settings_source": "product defaults plus declared overrides; dotenv disabled",
            "same_frame_rule": "exact normalized visible-content multiset equality",
        },
        "metrics": compute_pair_metrics(pairs),
        "by_change_type": {
            kind: compute_pair_metrics([r for r in pairs if r["change_type"] == kind])
            for kind in sorted({r["change_type"] for r in pairs})
        },
        "controls": {name: compute_pair_metrics(rows) for name, rows in controls.items()},
        "pairs": pairs,
    }


def main() -> None:
    """Run the paired evidence evaluation and emit a local JSON report."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Write the local JSON report to this file")
    args = parser.parse_args()
    output = json.dumps(run_paired_eval(), ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + "\n", encoding="utf-8")
    else:
        print(output)


if __name__ == "__main__":
    main()
