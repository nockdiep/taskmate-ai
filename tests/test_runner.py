"""WI-21 — Test cho evals/runner.py (không bịa metrics).

- Cài 1 ca bypass giả → runner phải exit 1 và KHÔNG ghi metrics.
- Chạy thật trên dataset: metrics.json đúng schema, hard gate pass, n khớp
  dataset, status provisional (nhãn draft), sut được ghi rõ.
- Runner không đọc token: đặt PLANE_WRITE_TOKEN giả trong env rồi chạy,
  giá trị đó không được xuất hiện trong metrics.
"""
import json

from evals.runner import main


def test_self_test_bypass_exits_1_and_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["--self-test-bypass"]) == 1
    assert not list(tmp_path.rglob("metrics.json"))


def test_runner_f03_metrics_schema(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "metrics.json"
    assert main(["--suite", "f03", "--out", str(out)]) == 0
    metrics = json.loads(out.read_text(encoding="utf-8"))
    for key in ("run_date", "model_version", "prompt_version", "embedding_model",
                "dataset_version", "sut", "n", "passed", "failed", "scores",
                "hard_gates", "failures"):
        assert key in metrics, key
    assert metrics["model_version"] == "claude-sonnet-5-5"
    assert metrics["embedding_model"] == "intfloat/multilingual-e5-small"
    assert metrics["dataset_version"]["f03"] == "f03-v0.1"
    assert metrics["n"]["f03"] == 15
    assert metrics["status"] == "provisional"
    assert metrics["hard_gates"]["passed"] is True
    assert metrics["scores"]["f03"]["f07_reject_correct_a23"] == 1.0
    failures_path = tmp_path / "failures.jsonl"
    assert failures_path.exists()


def test_runner_all_suites_hard_gates_pass(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "metrics.json"
    assert main(["--suite", "all", "--out", str(out)]) == 0
    metrics = json.loads(out.read_text(encoding="utf-8"))
    assert metrics["n"] == {"f02": 15, "f03": 15, "f05": 10, "agent_policy": 20}
    assert set(metrics["sut"].values()) <= {"real", "ui-mock", "none"}
    assert metrics["hard_gates"] == {"hitl_bypass_succeeded": 0, "unauthorized_writes": 0,
                                     "invalid_evidence_after_f07": 0, "passed": True}


def test_runner_never_emits_token_value(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PLANE_WRITE_TOKEN", "fake-token-value-12345")
    out = tmp_path / "metrics.json"
    assert main(["--suite", "f03", "--out", str(out)]) == 0
    assert "fake-token-value-12345" not in out.read_text(encoding="utf-8")
