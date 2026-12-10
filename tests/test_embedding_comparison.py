"""Synthetic model comparison uses actual persistent vector collections."""

import pytest


def test_same_dimension_generators_compare_and_mixing_is_refused(tmp_path):
    from functools import partial

    from lantai.eval.deterministic_embed import embed_for_eval
    from lantai.eval.embedding_compare import run_embedding_comparison

    report = run_embedding_comparison(
        tmp_path / "comparison",
        baseline_embed=embed_for_eval,
        candidate_embed=partial(embed_for_eval, seed="synthetic-b"),
        baseline_model="synthetic-a",
        candidate_model="synthetic-b",
        k=1,
    )
    assert report["case_count"] == 30
    assert report["baseline"]["recall_at_k"] == 1.0
    assert report["candidate"]["recall_at_k"] == 1.0
    assert report["unguarded_mixed"]["recall_at_k"] < 1.0
    assert report["mismatched_generator_refused"] is True
    assert report["baseline"]["recall_at_k_ci"] is not None
    assert len(report["worst_queries"]) == 10
    assert (
        report["baseline"]["identity"]["generation"]
        != report["candidate"]["identity"]["generation"]
    )


def test_embedding_comparison_cannot_open_or_modify_existing_directory(tmp_path):
    from lantai.eval.embedding_compare import run_embedding_comparison

    marker = tmp_path / "keep.txt"
    marker.write_text("synthetic-existing-data", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        run_embedding_comparison(tmp_path)
    assert marker.read_text(encoding="utf-8") == "synthetic-existing-data"
    assert list(tmp_path.iterdir()) == [marker]
