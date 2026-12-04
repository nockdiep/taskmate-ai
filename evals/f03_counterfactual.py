"""F03 — hai cặp counterfactual tối giản (kiểm chứng khả năng thích nghi theo DỮ LIỆU, không phải theo lời model nói).

Không phải framework tổng quát: đúng 2 cặp, mỗi cặp A (gốc) / B (đổi đúng MỘT nhóm dữ kiện), giữ nguyên yêu cầu công
việc. Gọi production F03 qua f03.eval_adapter (cùng đường Quick Eval). Mặc định cần LLM thật (LLM_API_KEY); test
offline truyền llm_client giả.

    python -m evals.f03_counterfactual --out evals/reports/f03-counterfactual.json

Cặp 1 — BẰNG CHỨNG (F03-006, ETL BigQuery): B bổ sung cho MEM-07 một Work Item ETL→BigQuery đã HOÀN THÀNH.
    Kỳ vọng hợp lý: MEM-07 tăng fit_level/thứ hạng và dẫn đúng Work Item mới. Không bắt buộc phải lên top-1.
Cặp 2 — WORKLOAD/DEADLINE (F03-013 với lịch sử đã đọc đủ, Work Item urgent hạn 20/11): B làm MEM-02 (top-1 ở A)
    gánh thêm 3 việc urgent quá hạn + 2 việc sắp đến hạn. Kỳ vọng hợp lý: rationale/limitations của MEM-02 nêu rủi ro
    tiến độ; thứ hạng CÓ THỂ đổi nhưng không bắt buộc (dữ liệu không có capacity/giờ).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from evals import datasets

PAIRS = ("evidence", "workload")


def _case(case_id: str):
    return next(c for c in datasets.load_dataset("f03") if c.case_id == case_id)


def _history_item(base, **update):
    return base.model_copy(update=update, deep=True)


def build_pairs() -> dict[str, tuple[Any, Any]]:
    """{pair: (A, B)} — các case đã sửa bằng model_copy (không ghi dataset)."""
    # ---- cặp 1: bằng chứng năng lực của MEM-07
    a1 = _case("F03-006")
    template = next(w for w in a1.work_history if w.state == "Done")
    etl = _history_item(template, work_item_id="MS-90", title="Pipeline ETL Python nạp dữ liệu đơn hàng vào BigQuery",
                        description="Viết job Python trích xuất bảng đơn hàng từ PostgreSQL, chuẩn hóa và nạp vào "
                                    "BigQuery theo lịch hằng đêm; có kiểm tra số dòng và cảnh báo khi lỗi.",
                        state="Done", priority="High", assignee_ids=["MEM-07"], labels=["Backend"],
                        target_date=date(2026, 11, 17), completed_at=date(2026, 11, 17))
    b1 = a1.model_copy(update={"case_id": "F03-006-CF-B", "work_history": [*a1.work_history, etl]}, deep=True)
    a1 = a1.model_copy(update={"case_id": "F03-006-CF-A"}, deep=True)

    # ---- cặp 2: workload/deadline của MEM-02 (lịch sử đọc đủ ở CẢ A và B để chỉ một biến thay đổi)
    base = _case("F03-013")
    draft = base.work_item_draft.model_copy(update={"priority": "urgent", "due_date": date(2026, 11, 20)})
    a2 = base.model_copy(update={"case_id": "F03-013-CF-A", "work_history_complete": True,
                                 "work_item_draft": draft}, deep=True)
    template = next(w for w in base.work_history if "MEM-02" in w.assignee_ids and w.state == "In Progress")
    extra = []
    for i, (title, due) in enumerate([
        ("Sửa lỗi trừ tiền hai lần khi thanh toán VNPay", date(2026, 11, 15)),
        ("Đối soát giao dịch VNPay lệch số tiền", date(2026, 11, 16)),
        ("Khóa đơn hàng khi hủy đồng thời từ hai thiết bị", date(2026, 11, 17)),
        ("Hoàn tiền tự động cho đơn hủy sau thanh toán", date(2026, 11, 19)),
        ("Cập nhật API trạng thái đơn cho đối tác vận chuyển", date(2026, 11, 20)),
    ]):
        extra.append(_history_item(template, work_item_id=f"MS-9{i + 1}", title=title, description=title + ".",
                                   state="In Progress", priority="Urgent", assignee_ids=["MEM-02"],
                                   target_date=due, completed_at=None))
    wl = dict(a2.workload)
    old = wl["MEM-02"]
    wl["MEM-02"] = old.model_copy(update={"open_count": old.open_count + 5, "overdue_count": old.overdue_count + 3,
                                          "due_soon_count": old.due_soon_count + 2})
    b2 = a2.model_copy(update={"case_id": "F03-013-CF-B", "work_history": [*a2.work_history, *extra],
                               "workload": wl}, deep=True)
    return {"evidence": (a1, b1), "workload": (a2, b2)}


def _summary(result: dict, focus: str) -> dict:
    cands = result.get("candidates") or []
    meta = result.get("_eval_meta") or {}
    focus_row = next((c for c in cands if c.get("member_id") == focus), None)
    return {
        "ranking": [(c["member_id"], c["fit_level"]) for c in cands],
        "focus_member": focus,
        "focus_rank": focus_row.get("rank") if focus_row else None,
        "focus_fit": focus_row.get("fit_level") if focus_row else None,
        "focus_evidence": focus_row.get("evidence_work_item_ids") if focus_row else None,
        "focus_rationale": focus_row.get("rationale") if focus_row else None,
        "focus_gaps": focus_row.get("gaps") if focus_row else None,
        "focus_limitations": focus_row.get("limitations") if focus_row else None,
        "limitations": result.get("limitations"),
        "latency_ms": meta.get("latency_ms"), "input_tokens": meta.get("input_tokens"),
        "output_tokens": meta.get("output_tokens"), "model_version": meta.get("model_version"),
        "prompt_version": meta.get("prompt_version"),
    }


FOCUS = {"evidence": "MEM-07", "workload": "MEM-02"}


def run(adapter, pairs: tuple[str, ...] = PAIRS) -> dict:
    built = build_pairs()
    out: dict[str, Any] = {}
    for name in pairs:
        a, b = built[name]
        ra, rb = adapter.predict(a), adapter.predict(b)
        out[name] = {"A": _summary(ra, FOCUS[name]), "B": _summary(rb, FOCUS[name])}
    return out


def main(argv: list[str] | None = None) -> int:
    from shared.config import load_dotenv
    load_dotenv()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="F03 counterfactual (2 cặp, 4 lần gọi model).")
    parser.add_argument("--out", type=Path, default=Path("evals/reports/f03-counterfactual.json"))
    args = parser.parse_args(argv)
    from f03.eval_adapter import F03RealModelEvalAdapter
    report = run(F03RealModelEvalAdapter())
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for name, pair in report.items():
        for side in ("A", "B"):
            r = pair[side]
            print(f"[{name}:{side}] ranking={r['ranking']} focus={r['focus_member']} rank={r['focus_rank']} "
                  f"fit={r['focus_fit']} ev={r['focus_evidence']} latency={r['latency_ms']} "
                  f"in={r['input_tokens']} out={r['output_tokens']} prompt={r['prompt_version']}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
