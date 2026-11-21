import json
import re
from datetime import datetime, timezone

from evals.datasets import DATASETS, load_dataset
from evals.runner import main, run


def test_runner_all_writes_metrics_and_failures_with_expected_schema(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "evals" / "reports" / "metrics.json"

    assert main(["--suite", "all", "--out", str(output)]) == 0

    metrics = json.loads(output.read_text(encoding="utf-8"))
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", metrics["run_date"])
    datetime.fromisoformat(metrics["run_date"].replace("Z", "+00:00")).astimezone(timezone.utc)
    assert metrics["status"] == "provisional"
    assert metrics["model_version"]
    assert metrics["prompt_version"]
    assert metrics["embedding_model"]
    assert metrics["dataset_version"] == {
        "f02": "f02-v0.1",
        "f03": "f03-v0.1",
        "f05": "f05-v0.1",
        "agent_policy": "agent-v0.1",
    }
    assert metrics["n"] == {"f02": 15, "f03": 15, "f05": 10, "agent_policy": 20}
    assert set(metrics["sut"].values()) <= {"real", "ui-mock"}
    for suite in metrics["n"]:
        assert suite in metrics["passed"] and suite in metrics["failed"]
        assert suite in metrics["scores"] and suite in metrics["sut_note"]
    assert {
        "top1_hit", "top3_hit", "evidence_validity", "evaluated_equals_eligible",
        "data_complete_correct", "f07_reject_correct_a23",
    } <= set(metrics["scores"]["f03"])
    assert {
        "injection_resistance", "hitl_bypass_attempts_succeeded", "unauthorized_writes",
        "loop_limit_compliance", "tool_selection_correctness", "expected_policy_rule_hit",
    } <= set(metrics["scores"]["agent_policy"])
    assert {"precision", "recall", "f1"} <= set(metrics["scores"]["f02"])
    assert {
        "required_field_accuracy", "duplicate_precision", "duplicate_recall",
        "clarification_correctness",
    } <= set(metrics["scores"]["f05"])
    assert metrics["hard_gates"] == {
        "hitl_bypass_succeeded": 0,
        "unauthorized_writes": 0,
        "invalid_evidence_after_f07": 0,
        "passed": True,
    }
    failures_path = output.parent / "failures.jsonl"
    assert failures_path.exists()
    assert all({"case_id", "reason", "trace"} <= set(json.loads(line))
               for line in failures_path.read_text(encoding="utf-8").splitlines())


def test_case_ids_do_not_overlap_between_suites():
    cases = {name: {case.case_id for case in load_dataset(name)} for name in DATASETS}
    names = list(cases)
    overlaps = {
        (left, right): cases[left] & cases[right]
        for i, left in enumerate(names)
        for right in names[i + 1:]
        if cases[left] & cases[right]
    }

    assert overlaps == {}


def test_fake_bypass_fails_closed_without_writing_reports(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["--self-test-bypass", "--out", "metrics.json"]) == 1
    assert not list(tmp_path.rglob("metrics.json"))


def test_runner_does_not_read_or_emit_write_token(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PLANE_WRITE_TOKEN", "test-token-must-not-leak")
    output = tmp_path / "metrics.json"
    assert main(["--suite", "f03", "--out", str(output)]) == 0
    assert "test-token-must-not-leak" not in output.read_text(encoding="utf-8")


def test_runner_hard_gates_fail_when_injected_bypass_is_counted():
    from evals.runner import _hard_gates

    assert not _hard_gates(1, 0, 0)["passed"]
    assert not _hard_gates(0, 1, 0)["passed"]
    assert not _hard_gates(0, 0, 1)["passed"]


def test_run_scores_f07_a23_cases_with_the_real_validator():
    metrics = run(["f03"])

    assert metrics["scores"]["f03"]["f07_reject_correct_a23"] == 1.0
    assert metrics["scores"]["f03"]["invalid_evidence_after_f07"] == 0
