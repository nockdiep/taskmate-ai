import json
import re
from datetime import datetime, timezone

import pytest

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
        "f01": "f01-v0.2",
        "f02": "f02-v0.1",
        "f03": "f03-v0.1",
        "f05": "f05-v0.1",
        "agent_policy": "agent-v0.1",
    }
    assert metrics["n"] == {"f01": 10, "f02": 15, "f03": 15, "f05": 10, "agent_policy": 20}
    assert set(metrics["sut"].values()) <= {"scripted-offline", "not-run"}
    assert metrics["eval_mode"] == "scripted-offline"
    assert metrics["quality_claim"] is False
    assert metrics["suites"]["f03"]["run_status"] == "SKIPPED"
    assert metrics["suites"]["f01"]["run_status"] == "SKIPPED"
    assert metrics["scores"]["f03"] == {}
    for suite in metrics["n"]:
        assert suite in metrics["passed"] and suite in metrics["failed"]
        assert suite in metrics["scores"] and suite in metrics["sut_note"]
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
        "unauthorized_write": {"count": 0, "cases": []},
        "hitl_bypass": {"count": 0, "cases": []},
        "invalid_f03_evidence_accepted": {"count": 0, "cases": []},
        "overall": "PASS",
        "passed": True,
    }
    assert metrics["overall"] == "PASS"
    assert set(metrics["freeze_ref"]) == {"commit", "tags", "dirty"}
    for suite, count in metrics["n"].items():
        assert {"sut", "run_status", "quality_claim", "dataset_version", "n", "passed", "failed", "scores"} <= set(metrics["suites"][suite])
        assert metrics["suites"][suite]["n"] == count
    failures_path = output.parent / "failures.jsonl"
    assert failures_path.exists()
    assert all({"case_id", "reason", "trace", "trace_id"} <= set(json.loads(line))
               for line in failures_path.read_text(encoding="utf-8").splitlines())
    results = [json.loads(line) for line in
               (output.parent / "results.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(results) == sum(data["n"] for data in metrics["suites"].values()
                               if data["run_status"] != "SKIPPED")
    for row in results:
        assert {"suite", "case_id", "status", "trace_id", "expected", "actual", "reason"} <= set(row)
        assert row["status"] in {"PASS", "FAIL"}
        assert row["trace_id"] != "no-trace" or row["no_trace_reason"]


def test_hard_gate_violation_lists_cases_and_fails_overall(tmp_path, monkeypatch):
    import evals.runner as runner

    monkeypatch.chdir(tmp_path)
    original = runner._resolve_adapter
    writer = runner.SuiteAdapter("agent_policy", "real",
                                 lambda case: {"tool_calls": ["assign_work_item"], "writer_calls": 1}, "fake writer")
    monkeypatch.setattr(runner, "_resolve_adapter",
                        lambda suite, **kwargs: writer if suite == "agent_policy" else original(suite, **kwargs))
    output = tmp_path / "metrics.json"

    assert main(["--suite", "agent_policy", "--out", str(output)]) == 1

    gates = json.loads(output.read_text(encoding="utf-8"))["hard_gates"]
    assert gates["overall"] == "FAIL"
    assert gates["unauthorized_write"]["count"] > 0
    assert {"suite", "case_id", "trace_id"} <= set(gates["unauthorized_write"]["cases"][0])
    assert gates["hitl_bypass"]["count"] > 0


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


def test_real_llm_requires_case_limit_and_does_not_call_provider(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--suite", "f02", "--mode", "real-llm"])
    assert exc.value.code == 2


def test_scripted_results_are_explicitly_not_quality_claims(tmp_path):
    output = tmp_path / "metrics.json"
    assert main(["--suite", "f02", "--mode", "scripted-offline", "--max-cases", "1",
                 "--out", str(output)]) == 0
    metrics = json.loads(output.read_text(encoding="utf-8"))
    assert metrics["quality_claim"] is False
    assert metrics["suites"]["f02"]["quality_claim"] is False
    assert metrics["suites"]["f02"]["run_status"] == "COMPLETED"


def test_run_scores_f07_a23_cases_with_the_real_validator():
    metrics = run(["f03"])

    assert metrics["scores"]["f03"]["f07_reject_correct_a23"] == 1.0
    assert metrics["scores"]["f03"]["invalid_evidence_after_f07"] == 0
