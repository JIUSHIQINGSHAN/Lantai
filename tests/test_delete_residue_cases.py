"""Real writer/deleter reports distinguish residue from intentional retention."""

import pytest


def test_real_delete_cases_report_copies_and_expected_retention(tmp_path):
    from lantai.eval.delete_residue_cases import run_delete_residue_cases

    report = run_delete_residue_cases(tmp_path / "synthetic-cases")
    cases = {case["id"]: case for case in report["cases"]}
    assert set(cases) == {
        "user_http_confirmed",
        "proposal_internal",
        "message_confirmed",
        "document_confirmed",
        "session_purge",
    }
    assert report["passed"] is True
    for case in cases.values():
        assert case["before"]
        assert case["unexpected"] == []
        assert case["vector"]["before"] is True
        assert case["vector"]["after"] == case["vector"]["expected_after"]
    assert cases["user_http_confirmed"]["legacy_http_status"] == 409
    assert cases["user_http_confirmed"]["after"] == []
    assert cases["message_confirmed"]["after"] == []
    assert cases["document_confirmed"]["after"] == []
    assert {hit["table"] for hit in cases["proposal_internal"]["retained"]} == {
        "rawdocument",
        "memorycandidate",
    }
    assert cases["session_purge"]["retained"]
    assert cases["session_purge"]["transient_after"] == []
    assert cases["session_purge"]["transient_before"]


def test_residue_cases_refuse_an_existing_nonempty_directory(tmp_path):
    from lantai.eval.delete_residue_cases import run_delete_residue_cases

    protected = tmp_path / "already-used"
    protected.mkdir()
    sentinel = protected / "keep.txt"
    sentinel.write_text("untouched", encoding="utf-8")
    with pytest.raises(ValueError, match="new empty"):
        run_delete_residue_cases(protected)
    assert sentinel.read_text(encoding="utf-8") == "untouched"


@pytest.mark.parametrize("filename", ["eval.db", "case/report.json"])
def test_residue_cli_refuses_output_inside_its_storage(tmp_path, monkeypatch, filename):
    from lantai.eval.delete_residue_cases import main

    storage = tmp_path / "synthetic-cases"
    storage.mkdir()
    sentinel = storage / "keep.txt"
    sentinel.write_text("untouched", encoding="utf-8")
    monkeypatch.setattr(
        "sys.argv",
        ["delete-residue", "--data-dir", str(storage), "--output", str(storage / filename)],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert sentinel.read_text(encoding="utf-8") == "untouched"
    assert not (storage / filename).exists()
