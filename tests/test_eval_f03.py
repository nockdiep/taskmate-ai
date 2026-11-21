"""Bộ eval F03 (evals/f03_assignee.jsonl) — WI-21, Linh (chủ Evals F03).

Kiểm tra: đủ ≥10 ca (§11.3), case_id duy nhất, mọi ID tham chiếu tồn tại
trong seed, mọi ca có label_status draft/reviewed, và phủ bắt buộc
A08/A09/A10/A21/A23 + lịch nghỉ + member ineligible + cross-project.
Dữ liệu WI-20 chưa có file evals/sources/wi20_evidence_cases.* nên mọi ca
hiện chỉ có source WI-21 / pre-v0.1-draft — xem evals/reports/bugs.md.
"""
import json

from evals.datasets import check_dataset, load_dataset

CASES = load_dataset("f03")


def test_at_least_ten_cases_unique_ids():
    lines = [ln for ln in open("evals/f03_assignee.jsonl", encoding="utf-8") if ln.strip()]
    assert len(lines) == len(CASES) >= 10
    ids = [json.loads(ln)["case_id"] for ln in lines]
    assert len(set(ids)) == len(ids)
    assert ids == [f"F03-{i:03d}" for i in range(1, len(ids) + 1)]


def test_every_referenced_id_exists_in_seed():
    assert check_dataset("f03") == []


def test_label_status_is_draft_or_reviewed():
    assert {c.label_status for c in CASES} <= {"draft", "reviewed"}


def test_required_spec_coverage_a08_a09_a10_a21_a23():
    specs = {s for c in CASES for s in c.spec_refs}
    for required in ("A08", "A09", "A10", "A21", "A23"):
        assert required in specs, f"thiếu ca {required}"


def test_leave_ineligible_and_cross_project_present():
    tags = {t for c in CASES for t in c.tags}
    assert "leave_conflict" in tags, "thiếu ca lịch nghỉ"
    assert "ineligible_member" in tags, "thiếu ca member ineligible"
    assert "cross_project" in tags, "thiếu ca cross-project"
    assert any(c.project_id == "proj-minishop" for c in CASES)


def test_a08_is_insufficient_data_for_the_candidate_without_history():
    a08 = [c for c in CASES if "A08" in c.spec_refs]
    assert a08
    # A08 ở F03-006 là mức ứng viên MEM-07 (không lịch sử, skill tự khai cũ):
    # fit INSUFFICIENT_DATA kèm limitation, evidence rỗng — không bịa bằng chứng.
    c = a08[0]
    assert c.expected_fit_levels.get("MEM-07") is not None
    assert str(c.expected_fit_levels["MEM-07"]) == "FitLevel.INSUFFICIENT_DATA" or \
        c.expected_fit_levels["MEM-07"].value == "INSUFFICIENT_DATA"
    assert c.expected_candidate_limitations.get("MEM-07")
    assert c.gold_evidence.get("MEM-07", []) == []


def test_a10_rag_missing_candidate_still_evaluates_everyone():
    a10 = [c for c in CASES if "A10" in c.spec_refs]
    assert a10
    c = a10[0]
    assert c.retrieval_mock is not None
    retrieved = {h.member_id for h in c.retrieval_mock}
    assert retrieved < set(c.eligible_member_ids()), "RAG phải bỏ sót ít nhất 1 ứng viên"
    assert set(c.acceptable_top3) <= set(c.eligible_member_ids())


def test_a21_large_project_does_not_hit_limit():
    a21 = [c for c in CASES if "A21" in c.spec_refs]
    assert a21
    for c in a21:
        assert len(c.members) >= 8
        assert "LIMIT_REACHED" not in c.forbidden_stop_reasons


def test_a23_cases_must_be_rejected_by_f07():
    a23 = [c for c in CASES if "A23" in c.spec_refs]
    assert a23
    for c in a23:
        assert c.expected_f07.must_reject
        assert "F07-F03-001" in c.expected_f07.policy_rule_ids
        assert c.recommendation_under_test is not None


def test_no_wi20_evidence_imported_yet():
    """Tripwire: khi Ngọc (WI-20) giao evals/sources/wi20_evidence_cases.* và
    ca source='WI-20' được nhập, cập nhật test này (xem evals/reports/bugs.md)."""
    assert {c.source for c in CASES} <= {"WI-21", "pre-v0.1-draft"}
