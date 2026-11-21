"""F03 MOCK — gợi ý tối đa 3 người theo LUẬT CỐ ĐỊNH để ghép luồng UI.

KHÔNG phải F03 thật (§5: LLM + evidence + RAG). Không dùng kết quả này để báo eval hay tuyên bố F03 PASS.
Vẫn tuân thủ output contract §5.5 (shared.models.Recommendation) để UI/F07 đọc đúng schema:
- Xét TOÀN BỘ eligible members (không lọc bằng top-k), dữ kiện workload do code đếm.
- Evidence chỉ là Work Item/skill có thật trong dữ liệu seed và đúng member.
- data_complete=false + limitation vì dữ liệu là seed demo (Gate G10 chưa đạt).
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta

from shared.models import (
    FitLevel,
    MemberSummary,
    Recommendation,
    RecommendationCandidate,
    RecommendAssigneesInput,
    RetrievalCoverage,
    SkillLevel,
    SkillProfile,
    SkillProvenance,
    WorkItemSummary,
    WorkloadSnapshot,
)

from .ports import PlaneReader, business_today
from .text import fold, keywords

MODEL_VERSION = 'mock-f03-rules-v0'
PROMPT_VERSION = 'n/a (mock, không gọi LLM)'
EMBEDDING_MODEL = 'none (mock, không có RAG)'
MAX_ELIGIBLE = 25
DUE_SOON_DAYS = 3

# Từ khóa → kỹ năng (đã bỏ dấu). Chỉ là luật mock để suy ra requirements từ tiêu đề/mô tả.
SKILL_KEYWORDS: dict[str, tuple[str, ...]] = {
    'Backend API': ('api', 'backend', 'fastapi', 'jwt', 'endpoint', 'server', 'node.js', 'rest'),
    'Frontend/UI': ('man hinh', 'giao dien', 'ui', 'streamlit', 'frontend', 'web', 'react', 'responsive'),
    'Kiểm thử': ('test', 'test case', 'kiem thu', 'qa', 'hoi quy', 'e2e', 'end-to-end', 'postman', 'hieu nang'),
    'Dữ liệu/Báo cáo': ('bao cao', 'so lieu', 'du lieu', 'eval', 'thong ke', 'pipeline', 'doanh thu', 'excel',
                        'bieu do'),
    'Quản lý dự án': ('ke hoach', 'tai lieu', 'huong dan', 'quy trinh', 'tong hop', 'sprint', 'hop'),
    # Nhóm bổ sung cho dữ liệu MiniShop (WI-03).
    'Mobile': ('mobile', 'android', 'ios', 'react native', 'ung dung di dong', 'thong bao day', 'app'),
    'DevOps': ('ci/cd', 'docker', 'devops', 'sentry', 'giam sat', 'trien khai', 'staging', 'redis'),
    'Thanh toán': ('vnpay', 'momo', 'thanh toan', 'cong thanh toan', 'doi soat', 'hoan tien'),
    'Cơ sở dữ liệu': ('csdl', 'schema', 'truy van', 'sql', 'postgresql', 'chi muc', 'database', 'ton kho'),
}
_FIT_ORDER = {FitLevel.HIGH: 0, FitLevel.MEDIUM: 1, FitLevel.LOW: 2, FitLevel.INSUFFICIENT_DATA: 3}


def _has(text: str, kw: str) -> bool:
    return re.search(rf'(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])', text) is not None


def requirements_for(text: str) -> list[str]:
    t = fold(text)
    return [skill for skill, kws in SKILL_KEYWORDS.items() if any(_has(t, k) for k in kws)]


def _matches(skill: str, item: WorkItemSummary) -> bool:
    t = f'{fold(item.title)} {fold(item.description)}'
    return any(_has(t, k) for k in SKILL_KEYWORDS.get(skill, ()))


class MockRecommender:
    def __init__(self, reader: PlaneReader, skill_profiles: list[SkillProfile],
                 leaves: list | None = None) -> None:
        self._r = reader
        self._skills = list(skill_profiles)
        # Lịch nghỉ (dữ liệu ngoài Plane): (member_id, start, end). Chỉ cảnh báo + xếp sau, KHÔNG tự loại.
        self._leaves = [(lv.member_id, lv.start, lv.end) for lv in (leaves or [])]

    def recommend(self, inp: RecommendAssigneesInput, *, now: datetime) -> Recommendation:
        pid = inp.project_id
        d = inp.work_item_draft
        text = ' '.join([d.title, d.description or '', *(d.acceptance_criteria or []), *d.required_skills])
        reqs = requirements_for(text)
        members_page = self._r.list_members(pid)
        items_page = self._r.search_work_items(pid)
        eligible = [m for m in members_page.items if m.status == 'active' and m.eligible]
        limitations = ['Dữ liệu seed demo (mock), không phải lịch sử Plane thật — Gate G10 chưa đạt.',
                       'Mock F03: xếp hạng bằng luật cố định để ghép module, KHÔNG phải suy luận LLM; '
                       'không dùng để báo eval.']
        if not reqs:
            limitations.append('Không suy ra được kỹ năng cụ thể từ mô tả công việc.')
        if not (members_page.complete and items_page.complete):
            limitations.append('Đọc danh sách thành viên/Work Item chưa đầy đủ.')
        evaluated = eligible[:MAX_ELIGIBLE]
        if len(eligible) > MAX_ELIGIBLE:
            limitations.append(f'Vượt {MAX_ELIGIBLE} thành viên đủ điều kiện: chưa đánh giá hết.')

        today = business_today(now)
        scored: list[tuple[tuple, RecommendationCandidate]] = []
        with_evidence = 0
        for m in evaluated:
            cand, has_ev = self._assess(pid, m, reqs, items_page.items, today, now)
            with_evidence += has_ev
            w = cand.workload_snapshot
            on_leave = self._leave_conflict(m.member_id, today, d.due_date)
            if on_leave:
                cand = cand.model_copy(update={
                    'gaps': [*cand.gaps, f'Nghỉ phép {on_leave} — có thể trùng thời hạn (lịch nghỉ ngoài Plane)'],
                    'limitations': [*cand.limitations, 'Cần xác nhận lịch làm việc trước khi giao.']})
            scored.append(((_FIT_ORDER[cand.fit_level], bool(on_leave), w.overdue_count, w.open_count,
                            fold(m.display_name)), cand))
        scored.sort(key=lambda x: x[0])
        top = [c.model_copy(update={'rank': i}) for i, (_, c) in enumerate(scored[:3], start=1)]

        coverage = RetrievalCoverage(
            read_complete=members_page.complete and items_page.complete, members_with_evidence=with_evidence,
            members_attempted=len(evaluated),
            source_counts={'skill_profiles': len([s for s in self._skills if s.project_id == pid]),
                           'work_items': len(items_page.items)},
            limitations=['Không có RAG/Chroma: dùng so khớp từ khóa trên tiêu đề (fallback cấu trúc §5.4).'])
        return Recommendation(
            recommendation_id=f'rec-{uuid.uuid4().hex[:12]}', project_id=pid, work_item_ref=None,
            requirements=reqs or ['(chưa xác định)'], candidates=top,
            eligible_member_ids=[m.member_id for m in eligible], evaluated_member_ids=[m.member_id for m in evaluated],
            data_complete=False, retrieval_coverage=coverage, limitations=limitations, model_version=MODEL_VERSION,
            prompt_version=PROMPT_VERSION, embedding_model=EMBEDDING_MODEL, evidence_snapshot_at=now)

    def _leave_conflict(self, member_id: str, today, due) -> str | None:
        """Khoảng nghỉ giao với [hôm nay, hạn chót] (không có hạn → 7 ngày tới) → chuỗi mô tả; ngược lại None."""
        horizon = due if due and due >= today else today + timedelta(days=7)
        for mid, start, end in self._leaves:
            if mid == member_id and start <= horizon and end >= today:
                return f'{start.strftime("%d/%m")}–{end.strftime("%d/%m")}'
        return None

    def _assess(self, pid: str, m: MemberSummary, reqs: list[str], items: list[WorkItemSummary], today,
                now: datetime) -> tuple[RecommendationCandidate, bool]:
        mine = [w for w in items if m.member_id in w.assignee_ids]
        open_items = [w for w in mine if not self._r.is_done(pid, w)]
        overdue = [w for w in open_items if w.due_date and w.due_date < today]
        due_soon = [w for w in open_items if w.due_date and today <= w.due_date <= today + timedelta(days=DUE_SOON_DAYS)]
        profiles = [s for s in self._skills if s.member_id == m.member_id and s.project_id == pid]
        skill_hits = [s for s in profiles if s.skill in reqs]
        ev_items = [w for w in mine if any(_matches(r, w) for r in reqs)]
        strong = any(s.level in (SkillLevel.ADVANCED, SkillLevel.EXPERT) for s in skill_hits)

        if skill_hits and ev_items and strong:
            fit = FitLevel.HIGH
        elif skill_hits or ev_items:
            fit = FitLevel.MEDIUM
        elif profiles or mine:
            fit = FitLevel.LOW
        else:
            fit = FitLevel.INSUFFICIENT_DATA

        covered = {s.skill for s in skill_hits} | {r for r in reqs for w in ev_items if _matches(r, w)}
        gaps = [f'Chưa có bằng chứng về {r}' for r in reqs if r not in covered]
        lims = []
        if any(s.provenance == SkillProvenance.SELF_REPORTED for s in skill_hits):
            lims.append('Hồ sơ kỹ năng tự khai, chưa xác minh.')
        if ev_items:
            lims.append('"Đã được giao" không tự chứng minh là người thực hiện chính hay làm tốt.')
        parts = []
        if skill_hits:
            parts.append('hồ sơ kỹ năng ' + ', '.join(f'{s.skill} ({s.level.value})' for s in skill_hits))
        if ev_items:
            parts.append(f'{len(ev_items)} Work Item liên quan đã được giao')
        rationale = ('Có ' + '; '.join(parts) + '.') if parts else 'Chưa có bằng chứng liên quan trong dữ liệu seed.'
        cand = RecommendationCandidate(
            member_id=m.member_id, display_name=m.display_name, rank=1, fit_level=fit, rationale=rationale,
            skill_evidence_refs=[s.skill_id for s in skill_hits],
            evidence_work_item_ids=[w.work_item_id for w in ev_items][:5],
            related_experience=[w.title for w in ev_items][:3], gaps=gaps, limitations=lims,
            workload_snapshot=WorkloadSnapshot(open_count=len(open_items), overdue_count=len(overdue),
                                               due_soon_count=len(due_soon), as_of=now))
        return cand, bool(skill_hits or ev_items)


def keywords_of(text: str) -> set[str]:  # tiện cho test
    return keywords(text)
