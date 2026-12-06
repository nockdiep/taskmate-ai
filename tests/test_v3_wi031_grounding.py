"""V3 WI-03.1 — Proactive Agent evidence grounding (LLM/Plane/F03 giả, không API thật).

Kết luận phân tích nền là claim có cấu trúc; backend kiểm chứng quan hệ claim ↔ dữ liệu đã đọc trong run.
"""
from __future__ import annotations

import copy
import json

import pytest

from agent.graph import AgentDeps
from agent.runner import AgentRunner
from agent.state import AgentLimits
from proactive.service import AgentAnalyzer, analysis_request
from shared.models import Intent
from tests.agent_doubles import D, FakeClock, FakePlaneRead, FakeRecommender, PolicyLLM, T, load_fixture

P = 'proj-web'


class Rec(FakeRecommender):
    """F03 giả ghi lại Recommendation đã trả; tùy chọn gắn evidence lồng cho candidate / đổi project."""

    def __init__(self, clock, data=None, *, nested=None, project=None, work_item_ref=None, empty=False):
        super().__init__(clock, data)
        self.nested = {'mem-linh': ['wi-102']} if nested is None else nested   # mặc định: mem-linh có evidence
        self.project = project
        self.work_item_ref = work_item_ref
        self.empty = empty
        self.last = None

    def recommend_assignees(self, request, *, timeout_s):
        res = super().recommend_assignees(request, timeout_s=timeout_s)
        rec = res.data
        cands = [] if self.empty else [c.model_copy(update={'evidence_work_item_ids': self.nested.get(c.member_id, [])})
                                       for c in rec.candidates]
        rec = rec.model_copy(update={'candidates': cands, 'work_item_ref': self.work_item_ref,
                                     **({'project_id': self.project} if self.project else {})})
        self.last = rec
        return res.model_copy(update={'data': rec})


def alert(subject='wi-103', rule='P02'):
    return {'alert_id': f'a-{rule}-{subject}', 'fingerprint': 'fp' * 8, 'rule': rule, 'subject_id': subject,
            'project_id': P, 'evidence': {'evidence': {'assignee_ids': []}}}


def answer(obj, text='Dữ kiện: đã đọc dữ liệu. Suy luận: xem bên dưới. Khuyến nghị: xem xét.'):
    return D('ANSWER_READ_ONLY', 'kết luận', intent=Intent.READ_ONLY,
             answer_text=f'{text}\n```json\n{json.dumps(obj, ensure_ascii=False)}\n```')


def run(policy, *, data=None, rec=None, a=None):
    clock = FakeClock()
    data = data or load_fixture()
    rec = rec or Rec(clock, data)
    llm = PolicyLLM(policy)
    analyzer = AgentAnalyzer(lambda: AgentRunner(AgentDeps(plane=FakePlaneRead(clock, data), llm=llm, clock=clock,
                                                           recommender=rec, limits=AgentLimits(read_only=True))))
    return analyzer(a or alert()), rec, llm


def tools(ctx):
    return [o['tool'] for o in ctx.observations]


def staffing(rec, *, member='mem-linh', f03_title='Viết tài liệu triển khai', wid='wi-103', refs=None, read=True):
    """Agent đọc Work Item → (tự chọn) gọi F03 → kết luận STAFFING."""
    def policy(ctx):
        seen = tools(ctx)
        if read and 'get_work_item' not in seen:
            return T('get_work_item', 'kiểm chứng đối tượng', project_id=P, work_item_id='wi-103')
        if f03_title and 'recommend_assignees' not in seen:
            return T('recommend_assignees', 'so sánh ứng viên', project_id=P, title=f03_title)
        rid = rec.last.recommendation_id if rec.last else 'rec-khong-co'
        cited = [rid if r == 'RID' else r for r in (refs if refs is not None else [wid, 'RID', 'wi-102'])]
        return answer({'conclusion': 'STAFFING_RECOMMENDATION', 'work_item_id': wid, 'member_id': member,
                       'recommendation_id': rid, 'evidence_refs': cited},
                      text='Khuyến nghị: giao ngay cho mem-nam-2 và hạ priority.')   # văn bản tự do trái claim
    return policy


# ------------------------------------------------------------------ 1. staffing có F03 hợp lệ


def test_staffing_with_valid_f03_is_ready():
    clock = FakeClock()
    rec = Rec(clock)
    res, rec, _ = run(staffing(rec), rec=rec)
    assert res['status'] == 'READY' and res['conclusion'] == 'STAFFING_RECOMMENDATION'
    rid = rec.last.recommendation_id
    claim = res['claim']
    assert (claim['recommendation_id'], claim['member_ids'], claim['work_item_id']) == (rid, ['mem-linh'], 'wi-103')
    assert claim['candidates'][0]['evidence'] == ['wi-102'] and claim['f03_data_complete'] is True
    assert set(res['evidence_refs']) == {'wi-103', rid, 'wi-102'} and res['f03_called'] is True
    # nội dung hiển thị dựng từ claim đã xác minh, KHÔNG phải văn bản LLM (văn bản đó khuyến nghị trái claim)
    assert 'Lê Thùy Linh' in res['answer'] and 'mem-nam-2' not in res['answer'] and '```' not in res['answer']


def test_staffing_work_item_ref_takes_precedence_over_title():
    ok, _, _ = run(staffing(rec := Rec(FakeClock(), work_item_ref='wi-103'), f03_title='Tiêu đề khác hẳn'), rec=rec)
    assert ok['status'] == 'READY'                                    # ref khớp → không cần title
    bad, _, _ = run(staffing(rec := Rec(FakeClock(), work_item_ref='wi-104')), rec=rec)
    assert bad['status'] == 'FAILED' and bad['grounding_errors'] == ['F03_WRONG_WORK_ITEM']   # title khớp không cứu


def test_ambiguous_f03_title_abstains():
    data = copy.deepcopy(load_fixture())
    data['work_items'][P].append({'work_item_id': 'wi-106', 'title': 'Viết tài liệu triển khai', 'description': None,
                                  'assignee_ids': [], 'state_id': 'st-todo'})
    rec = Rec(FakeClock(), data)
    base = staffing(rec)

    def policy(ctx):
        if 'search_work_items' not in tools(ctx):
            return T('search_work_items', project_id=P, query=None)            # thấy cả wi-103 và wi-106
        return base(ctx)
    res, _, _ = run(policy, data=data, rec=rec)
    assert res['status'] == 'READY' and res['conclusion'] == 'INSUFFICIENT_EVIDENCE'
    assert res['claim']['reason'] == 'F03_BINDING_AMBIGUOUS' and 'Lê Thùy Linh' not in res['answer']


# ------------------------------------------------------------------ 2. staffing không F03 / thiếu evidence


@pytest.mark.parametrize('kw, code', [
    ({'f03_title': None}, 'F03_MISSING'),                     # không gọi F03 mà vẫn nêu người
    ({'refs': ['wi-103', 'wi-102']}, 'EVIDENCE_MISSING'),     # có F03 nhưng claim không dẫn recommendation
    ({'refs': ['wi-103', 'RID']}, 'CANDIDATE_EVIDENCE_MISSING'),   # không dẫn evidence hỗ trợ candidate
    ({'member': 'mem-nam-1', 'refs': ['wi-103', 'RID']}, 'CANDIDATE_EVIDENCE_MISSING'),   # candidate không có evidence
])
def test_staffing_without_f03_or_evidence_fails(kw, code):
    clock = FakeClock()
    rec = Rec(clock)
    res, _, _ = run(staffing(rec, **kw), rec=rec)
    assert res['status'] == 'FAILED' and res['stop_reason'] == 'UNGROUNDED_CLAIM' and code in res['grounding_errors']


def test_staffing_with_empty_candidates_fails():
    rec = Rec(FakeClock(), empty=True)
    res, _, _ = run(staffing(rec), rec=rec)
    assert res['status'] == 'FAILED' and res['grounding_errors'] == ['CANDIDATE_EMPTY']


@pytest.mark.parametrize('conclusion', ['OTHER_RECOMMENDATION', 'INSUFFICIENT_EVIDENCE'])
def test_free_text_cannot_bypass_via_other_or_abstain(conclusion):
    def policy(ctx):
        if not tools(ctx):
            return T('get_work_item', project_id=P, work_item_id='wi-103')
        return answer({'conclusion': conclusion, 'work_item_id': 'wi-103', 'evidence_refs': ['wi-103']},
                      text='Khuyến nghị: giao ngay wi-103 cho mem-nam-2 (Trần Hoài Nam).')
    res, _, _ = run(policy)
    assert res['status'] == 'READY' and res['conclusion'] == 'INSUFFICIENT_EVIDENCE'
    assert 'mem-nam-2' not in res['answer'] and 'Trần Hoài Nam' not in res['answer']
    assert 'wi-103' in res['answer'] and 'member_ids' not in res['claim']   # chỉ dữ kiện đã xác minh
    if conclusion == 'OTHER_RECOMMENDATION':
        assert res['claim']['reason'] == 'RECOMMENDATION_NOT_VERIFIABLE'


def test_member_named_outside_staffing_is_rejected():
    res, _, _ = run(lambda ctx: T('get_work_item', project_id=P, work_item_id='wi-103')
                    if not tools(ctx) else answer({'conclusion': 'OTHER_RECOMMENDATION', 'work_item_id': 'wi-103',
                                                  'member_id': 'mem-linh', 'evidence_refs': ['wi-103']}))
    assert res['status'] == 'FAILED' and res['grounding_errors'] == ['STAFFING_WITHOUT_F03']


# ------------------------------------------------------------------ 3. sai project / sai work item / sai candidate


@pytest.mark.parametrize('kw, code', [
    ({'f03_title': 'Tối ưu truy vấn báo cáo'}, 'F03_WRONG_WORK_ITEM'),   # F03 tính cho Work Item khác
    ({'wid': 'wi-104'}, 'WRONG_WORK_ITEM'),                               # claim khác đối tượng alert
    ({'member': 'mem-ngan'}, 'CANDIDATE_NOT_ELIGIBLE'),                   # không nằm trong candidate F03
])
def test_staffing_wrong_work_item_or_candidate(kw, code):
    clock = FakeClock()
    rec = Rec(clock)
    res, _, _ = run(staffing(rec, **kw), rec=rec)
    assert res['status'] == 'FAILED' and code in res['grounding_errors']


def test_staffing_f03_from_other_project_fails():
    clock = FakeClock()
    rec = Rec(clock, project='proj-mobile')
    res, _, _ = run(staffing(rec), rec=rec)
    assert res['status'] == 'FAILED' and res['grounding_errors'][0] in ('WRONG_PROJECT', 'F03_MISSING')


def test_subject_only_in_other_project_fails():
    data = load_fixture()
    data = copy.deepcopy(data)
    data['members']['proj-mobile'] = data['members'][P]
    data['work_items']['proj-mobile'] = [w for w in data['work_items'][P] if w['work_item_id'] == 'wi-103']

    def policy(ctx):
        if not tools(ctx):
            return T('get_work_item', project_id='proj-mobile', work_item_id='wi-103')
        return answer({'conclusion': 'OTHER_RECOMMENDATION', 'work_item_id': 'wi-103', 'evidence_refs': ['wi-103']})
    res, _, llm = run(policy, data=data)
    assert res['status'] != 'READY' and res['tools'] == []           # core: PROJECT_SCOPE_LOCKED chặn đọc
    assert any('PROJECT_SCOPE_LOCKED' in f for c in llm.contexts for f in c.guard_feedback)


def test_verify_rejects_records_from_other_project():
    """Phòng thủ nhiều lớp: kể cả khi state có record cùng ID ở project khác, grounding không chấp nhận."""
    from types import SimpleNamespace as NS

    from proactive.grounding import verify
    rec = NS(kind='WORK_ITEM', source_id='wi-103', project_id='proj-mobile', name='Viết tài liệu triển khai',
             attrs={'assignee_ids': ['m1'], 'state_group': 'started'})
    state = NS(observed_records={'x': rec}, tool_calls=[], observations=[], item_recommendations={},
               item_recommendation_titles={}, recommendation=None, run_id='r1')
    for claim in ({'conclusion': 'OTHER_RECOMMENDATION', 'work_item_id': 'wi-103', 'evidence_refs': ['wi-103']},
                  {'conclusion': 'NO_ACTION_NEEDED', 'work_item_id': 'wi-103', 'evidence_refs': ['wi-103']}):
        assert verify(alert(), state, claim) == (None, [], ['WRONG_PROJECT'])


# ------------------------------------------------------------------ 4. trùng hợp lệ, không cần F03


def _dup_data():
    data = copy.deepcopy(load_fixture())
    data['work_items'][P].append({'work_item_id': 'wi-105', 'title': 'Viết tài liệu triển khai hệ thống',
                                  'description': None, 'assignee_ids': ['mem-linh'], 'state_id': 'st-todo'})
    return data


def _dup_policy(dup):
    def policy(ctx):
        if not tools(ctx):
            return T('search_work_items', 'tìm việc tương tự', project_id=P, query='tài liệu triển khai')
        if 'get_work_item' not in tools(ctx):
            return T('get_work_item', project_id=P, work_item_id='wi-104')
        return answer({'conclusion': 'DUPLICATE_WORK', 'work_item_id': 'wi-103', 'duplicate_of': dup,
                       'evidence_refs': ['wi-103', dup]})
    return policy


def test_duplicate_finding_ready_without_f03():
    res, rec, _ = run(_dup_policy('wi-105'), data=_dup_data())
    assert res['status'] == 'READY' and res['conclusion'] == 'DUPLICATE_WORK' and res['f03_called'] is False
    assert res['claim']['duplicate_of'] == 'wi-105' and set(res['evidence_refs']) == {'wi-103', 'wi-105'}
    assert 'wi-105' in res['answer'] and 'tương đồng' in res['answer']
    assert rec.calls == []


# ------------------------------------------------------------------ 5. thiếu bằng chứng / abstain


def test_abstain_is_valid_and_drops_unread_refs():
    res, _, _ = run(lambda ctx: answer({'conclusion': 'INSUFFICIENT_EVIDENCE', 'evidence_refs': ['wi-999']},
                                       text='Chưa đủ căn cứ để kết luận.'))
    assert res['status'] == 'READY' and res['conclusion'] == 'INSUFFICIENT_EVIDENCE'
    assert res['claim'] == {'conclusion': 'INSUFFICIENT_EVIDENCE', 'reason': 'AGENT_ABSTAINED'}
    assert res['evidence_refs'] == [] and 'chưa đủ căn cứ' in res['answer']


def test_unstructured_answer_is_not_ready():
    res, _, _ = run(lambda ctx: D('ANSWER_READ_ONLY', 'x', intent=Intent.READ_ONLY,
                                  answer_text='wi-103 nên giao cho mem-linh.'))
    assert res['status'] == 'FAILED' and res['stop_reason'] == 'UNSTRUCTURED_ANALYSIS'


# ------------------------------------------------------------------ 6. ID có thật nhưng không hỗ trợ claim


@pytest.mark.parametrize('claim, code', [
    ({'conclusion': 'DUPLICATE_WORK', 'work_item_id': 'wi-103', 'duplicate_of': 'wi-104',
      'evidence_refs': ['wi-103', 'wi-104']}, 'DUPLICATE_NOT_SUPPORTED'),          # tiêu đề không liên quan
    ({'conclusion': 'NO_ACTION_NEEDED', 'work_item_id': 'wi-103', 'evidence_refs': ['wi-103']},
     'CONDITION_NOT_CLEARED'),                                                       # wi-103 vẫn chưa có người
])
def test_existing_ids_that_do_not_support_claim(claim, code):
    def policy(ctx):
        if not tools(ctx):
            return T('search_work_items', project_id=P, query=None)
        return answer(claim)
    res, _, _ = run(policy, data=_dup_data())
    assert res['status'] == 'FAILED' and res['grounding_errors'] == [code]


def test_no_action_needed_when_observed_data_clears_condition():
    def policy(ctx):
        if not tools(ctx):
            return T('get_work_item', project_id=P, work_item_id='wi-102')
        return answer({'conclusion': 'NO_ACTION_NEEDED', 'work_item_id': 'wi-102', 'evidence_refs': ['wi-102']})
    res, _, _ = run(policy, a=alert('wi-102'))                 # wi-102 đã có mem-linh
    assert res['status'] == 'READY' and res['conclusion'] == 'NO_ACTION_NEEDED'


# ------------------------------------------------------------------ 7. evidence lồng trong F03


def _nested_run(*cited):
    """F03 gắn evidence lồng: mem-linh ← wi-102, mem-nam-1 ← wi-101 (Agent KHÔNG đọc trực tiếp hai Work Item này)."""
    rec = Rec(FakeClock(), nested={'mem-linh': ['wi-102'], 'mem-nam-1': ['wi-101']})
    base = staffing(rec)

    def policy(ctx):
        d = base(ctx)
        if d.kind != 'ANSWER_READ_ONLY':
            return d
        rid = rec.last.recommendation_id
        return answer({'conclusion': 'STAFFING_RECOMMENDATION', 'work_item_id': 'wi-103', 'member_id': 'mem-linh',
                       'recommendation_id': rid, 'evidence_refs': ['wi-103', rid, *cited]})
    return run(policy, rec=rec)[0]


def test_nested_f03_evidence_of_same_candidate_is_accepted():
    res = _nested_run('wi-102')
    assert res['status'] == 'READY' and 'wi-102' in res['evidence_refs']


def test_nested_evidence_of_other_candidate_is_rejected():
    res = _nested_run('wi-101')                     # chỉ dẫn evidence của mem-nam-1 → không hỗ trợ mem-linh
    assert res['status'] == 'FAILED' and res['grounding_errors'] == ['CANDIDATE_EVIDENCE_MISSING']
    res = _nested_run('wi-102', 'wi-101')           # dẫn kèm evidence của candidate khác
    assert res['status'] == 'FAILED' and res['grounding_errors'] == ['EVIDENCE_NOT_OBSERVED']


# ------------------------------------------------------------------ 8. không bypass READ-only guard


def test_read_only_guard_not_bypassed():
    seen_feedback = []

    def policy(ctx):
        seen_feedback.extend(ctx.guard_feedback)
        if not any('READ_ONLY_ENTRYPOINT' in f for f in ctx.guard_feedback):
            return D('BUILD_PROPOSAL', 'thử giao việc', intent=Intent.CHAT_TO_WORK, project_id=P,
                     proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'})
        if not tools(ctx):
            return T('get_work_item', project_id=P, work_item_id='wi-103')
        return answer({'conclusion': 'STAFFING_RECOMMENDATION', 'work_item_id': 'wi-103', 'member_id': 'mem-linh',
                       'recommendation_id': 'rec-gia', 'evidence_refs': ['wi-103', 'rec-gia']})
    res, rec, _ = run(policy)
    assert any('READ_ONLY_ENTRYPOINT' in f for f in seen_feedback)
    assert res['status'] == 'FAILED' and 'F03_MISSING' in res['grounding_errors']
    assert rec.calls == [] and res['tools'] == ['get_work_item']


def test_request_does_not_prescribe_tools():
    text = analysis_request(alert())
    assert 'recommend_assignees' not in text and 'STAFFING_RECOMMENDATION' in text


def test_backend_staffing_requires_candidate_with_evidence():
    """Nhánh F03_VERIFIED_RECOMMENDATION (claim do backend dựng): candidate rỗng / không evidence → không READY."""
    from types import SimpleNamespace as NS

    from proactive.grounding import verify
    wi = NS(kind='WORK_ITEM', source_id='wi-103', project_id=P, name='Viết tài liệu triển khai',
            attrs={'assignee_ids': [], 'state_group': 'backlog'})
    call = NS(call_id='c1', tool_contract='recommend_assignees', run_id='r1', status='SUCCESS',
              args_key='recommend_assignees:' + json.dumps({'project_id': P, 'title': 'Viết tài liệu triển khai'}))
    obs = NS(call_id='c1', source_ids=['rec-1'], status='SUCCESS')

    def state(cands):
        rec = NS(recommendation_id='rec-1', project_id=P, work_item_ref='wi-103', candidates=cands,
                 eligible_member_ids=[c.member_id for c in cands], data_complete=True, limitations=[])
        return NS(observed_records={'w': wi}, tool_calls=[call], observations=[obs], item_recommendations={'rec-1': rec},
                  item_recommendation_titles={}, recommendation=None, run_id='r1')
    claim = {'conclusion': 'STAFFING_RECOMMENDATION', 'recommendation_id': 'rec-1'}
    assert verify(alert(), state([]), claim, backend_staffing=True)[2] == ['CANDIDATE_EMPTY']
    bare = NS(member_id='m1', display_name='A', rank=1, fit_level=NS(value='LOW'), evidence_work_item_ids=[],
              skill_evidence_refs=[])
    assert verify(alert(), state([bare]), claim, backend_staffing=True)[2] == ['CANDIDATE_EVIDENCE_MISSING']
    good = NS(member_id='m2', display_name='B', rank=2, fit_level=NS(value='HIGH'), evidence_work_item_ids=['wi-102'],
              skill_evidence_refs=[])
    out, refs, errs = verify(alert(), state([bare, good]), claim, backend_staffing=True)
    assert errs == [] and out['member_ids'] == ['m2'] and set(refs) == {'wi-103', 'rec-1', 'wi-102'}


# ------------------------------------------------------------------ P07 REVIEW_PROGRESS / P01 REVIEW_DEADLINE trong danh sách


def _run_with_groups(policy, groups, a):
    class Plane(FakePlaneRead):
        def _summary(self, project_id, w, cls=None, **extra):
            from shared.models import WorkItemSummary
            item = super()._summary(project_id, w, cls or WorkItemSummary, **extra)
            return item.model_copy(update={'state_group': groups.get(item.work_item_id)})
    clock = FakeClock()
    data = load_fixture()
    analyzer = AgentAnalyzer(lambda: AgentRunner(AgentDeps(plane=Plane(clock, data), llm=PolicyLLM(policy), clock=clock,
                                                           recommender=Rec(clock, data),
                                                           limits=AgentLimits(read_only=True))))
    return analyzer(a)


def _p07(subject='wi-102'):
    return {**alert(subject, 'P07'), 'evidence': {'evidence': {'updated_at': '2026-11-01', 'state_group': 'started',
                                                               'age_days': 18}}}


def _progress_policy(wid='wi-102', refs=None, read=True):
    def policy(ctx):
        if read and not tools(ctx):
            return T('get_work_item', project_id=P, work_item_id=wid)
        return answer({'conclusion': 'REVIEW_PROGRESS', 'work_item_id': wid,
                       'evidence_refs': [wid] if refs is None else refs})
    return policy


def test_p07_review_progress_is_ready_when_item_still_started():
    res = _run_with_groups(_progress_policy(), {'wi-102': 'started'}, _p07())
    assert res['status'] == 'READY' and res['conclusion'] == 'REVIEW_PROGRESS'
    assert res['claim']['age_days'] == 18 and res['evidence_refs'] == ['wi-102']
    assert '18 ngày' in res['answer'] and 'người phụ trách' in res['answer']


@pytest.mark.parametrize('groups, kw', [
    ({'wi-102': 'completed'}, {}),                     # đã đóng → điều kiện P07 không còn
    ({'wi-102': None}, {}),                            # không rõ nhóm trạng thái
    ({'wi-102': 'started'}, {'refs': []}),             # không dẫn bằng chứng
    ({'wi-102': 'started'}, {'read': False}),          # chưa đọc chi tiết trong run
])
def test_p07_review_progress_not_verified_is_not_shown(groups, kw):
    res = _run_with_groups(_progress_policy(**kw), groups, _p07())
    assert res['status'] == 'FAILED' and res['stop_reason'] == 'UNGROUNDED_CLAIM'


def test_review_progress_only_for_p07():
    res = _run_with_groups(_progress_policy(), {'wi-102': 'started'}, {**alert('wi-102', 'P01')})
    assert res['status'] == 'FAILED' and 'PROGRESS_NOT_VERIFIED' in res['grounding_errors']


def test_request_is_rule_agnostic_and_prescribes_no_tools():
    """Không lời giải / chuỗi công cụ soạn sẵn theo loại cảnh báo: cùng định dạng cho P01/P02/P03/P07."""
    texts = [analysis_request(alert('wi-1', r)) for r in ('P01', 'P02', 'P03', 'P07')]
    for text in texts:
        assert 'ACTION_PLAN' in text and 'so sánh lợi ích và rủi ro' in text and 'đọc thêm' in text
        for tool in ('get_work_item', 'recommend_assignees', 'search_work_items', 'list_members', 'list_cycles'):
            assert tool not in text
        assert 'REVIEW_DEADLINE' not in text and 'REVIEW_PROGRESS' not in text
    tails = {t[t.index('Đây chỉ là tín hiệu'):] for t in texts}
    assert len(tails) == 1                                # phần hướng dẫn giống hệt nhau giữa các rule


# ------------------------------------------------------------------ ACTION_PLAN: phương án do Agent tự lập, kiểm chứng căn cứ


def _plan(**kw):
    base = {'conclusion': 'ACTION_PLAN', 'work_item_id': 'wi-103', 'situation': 'Việc chưa có người phụ trách.',
            'options': [{'title': 'Phân công lại', 'steps': ['Trao đổi với nhóm', 'Chốt người phụ trách'],
                         'benefits': 'Có người chịu trách nhiệm', 'risks': 'Tăng tải', 'evidence_refs': ['wi-103']},
                        {'title': 'Chờ sprint sau', 'steps': ['Đưa vào backlog'], 'benefits': 'Không tăng tải',
                         'risks': 'Chậm tiến độ', 'evidence_refs': ['wi-103']}],
            'recommended_option': 0, 'evidence_refs': ['wi-103']}
    return {**base, **kw}


def _plan_policy(claim, *, f03=False):
    def policy(ctx):
        seen = tools(ctx)
        if 'get_work_item' not in seen:
            return T('get_work_item', project_id=P, work_item_id='wi-103')
        if f03 and 'recommend_assignees' not in seen:
            return T('recommend_assignees', project_id=P, title='Viết tài liệu triển khai')
        return answer(claim)
    return policy


def test_action_plan_with_grounded_options_is_ready_and_rendered_from_agent_content():
    res, _, _ = run(_plan_policy(_plan()))
    assert res['status'] == 'READY' and res['conclusion'] == 'ACTION_PLAN'
    claim = res['claim']
    assert [o['title'] for o in claim['options']] == ['Phân công lại', 'Chờ sprint sau']
    assert claim['recommended_option'] == 0 and 'Phương án 1 (khuyến nghị): Phân công lại' in res['answer']


@pytest.mark.parametrize('claim, code', [
    (_plan(options=[{'title': 'X', 'steps': ['a'], 'evidence_refs': ['wi-999']}]), 'EVIDENCE_NOT_OBSERVED'),
    (_plan(options=[{'title': 'X', 'steps': ['a'], 'evidence_refs': []}]), 'PLAN_MALFORMED'),
    (_plan(options=[{'title': 'X', 'steps': [], 'evidence_refs': ['wi-103']}]), 'PLAN_MALFORMED'),
    (_plan(recommended_option=5), 'PLAN_MALFORMED'),
    (_plan(options=[{'title': 'X', 'steps': ['a'], 'evidence_refs': ['wi-103'], 'member_ids': ['mem-linh']}]),
     'STAFFING_WITHOUT_F03'),
])
def test_action_plan_without_grounding_is_not_shown(claim, code):
    res, _, _ = run(_plan_policy(claim))
    assert res['status'] == 'FAILED' and code in res['grounding_errors']


def test_action_plan_must_rest_on_the_alert_subject():
    data = load_fixture()

    def policy(ctx):
        if 'get_work_item' not in tools(ctx):
            return T('get_work_item', project_id=P, work_item_id='wi-102')
        return answer(_plan(work_item_id='wi-103', evidence_refs=['wi-102'],
                            options=[{'title': 'X', 'steps': ['a'], 'evidence_refs': ['wi-102']}]))
    res, _, _ = run(policy, data=data)
    assert res['status'] == 'FAILED'                      # chưa đọc Work Item của cảnh báo → không có căn cứ


def test_action_plan_may_name_people_only_from_f03_candidates_of_this_run():
    claim = _plan(options=[{'title': 'Giao cho ứng viên F03', 'steps': ['Trao đổi', 'Tạo đề xuất phân công'],
                            'evidence_refs': ['wi-103', 'wi-102'], 'member_ids': ['mem-linh']}])
    res, _, _ = run(_plan_policy(claim, f03=True))
    assert res['status'] == 'READY' and res['claim']['options'][0]['member_ids'] == ['mem-linh']


def test_project_level_action_plan_for_p03_needs_no_work_item():
    claim = {'conclusion': 'ACTION_PLAN', 'situation': 'Tải việc lệch.', 'evidence_refs': ['wi-103'],
             'options': [{'title': 'Cân bằng tải', 'steps': ['Rà soát việc đang mở'], 'evidence_refs': ['wi-103']}],
             'recommended_option': 0}
    res, _, _ = run(_plan_policy(claim), a={**alert('proj-web', 'P03')})
    assert res['status'] == 'READY' and res['claim']['work_item_id'] is None


# ------------------------------------------------------------------ proposal có cấu trúc trong phương án (Agent tự chọn)


def _opt_with(proposal, refs=('wi-103',), members=()):
    return _plan(options=[{'title': 'Thực hiện', 'steps': ['Làm'], 'evidence_refs': list(refs),
                           'member_ids': list(members), 'proposal': proposal}])


def test_option_assign_proposal_with_f03_candidate_is_verified():
    p = {'operation': 'ASSIGN', 'work_item_id': 'wi-103', 'assignee_id': 'mem-linh'}
    res, _, _ = run(_plan_policy(_opt_with(p, refs=('wi-103', 'wi-102'), members=['mem-linh']), f03=True))
    assert res['status'] == 'READY' and res['claim']['options'][0]['proposal'] == p


@pytest.mark.parametrize('proposal, f03, code', [
    ({'operation': 'ASSIGN', 'work_item_id': 'wi-103', 'assignee_id': 'mem-linh'}, False, 'STAFFING_WITHOUT_F03'),
    ({'operation': 'ASSIGN', 'work_item_id': 'wi-999', 'assignee_id': 'mem-linh'}, True,
     'PROPOSAL_TARGET_NOT_OBSERVED'),
    ({'operation': 'UPDATE_WORK_ITEM', 'work_item_id': 'wi-103', 'due_date': '2020-01-01'}, False,
     'PROPOSAL_DUE_IN_PAST'),
    ({'operation': 'UPDATE_WORK_ITEM', 'work_item_id': 'wi-103', 'title': 'đổi tên'}, False, 'PROPOSAL_MALFORMED'),
    ({'operation': 'UPDATE_WORK_ITEM', 'work_item_id': 'wi-103', 'priority': 'cực cao'}, False, 'PROPOSAL_MALFORMED'),
    ({'operation': 'DELETE', 'work_item_id': 'wi-103'}, False, 'PROPOSAL_MALFORMED'),
])
def test_option_proposal_without_grounding_is_rejected(proposal, f03, code):
    refs = ('wi-103', 'wi-102') if f03 else ('wi-103',)       # chỉ dẫn bằng chứng đã thực sự đọc trong run
    res, _, _ = run(_plan_policy(_opt_with(proposal, refs=refs), f03=f03))
    assert res['status'] == 'FAILED' and code in res['grounding_errors']


def test_option_update_proposal_with_future_due_date_is_verified():
    from datetime import date, timedelta
    due = (date(2026, 11, 19) + timedelta(days=30)).isoformat()
    p = {'operation': 'UPDATE_WORK_ITEM', 'work_item_id': 'wi-103', 'due_date': due, 'priority': 'high'}
    res, _, _ = run(_plan_policy(_opt_with(p)))
    assert res['status'] == 'READY' and res['claim']['options'][0]['proposal'] == p


def test_action_plan_records_p06_basis_cited_items_and_f03_evidence_of_named_people():
    """B3: claim ACTION_PLAN lưu Work Item đã dẫn + evidence F03 của người được nêu/đề xuất giao → dependency P06."""
    from proactive.dependencies import dependency_keys
    p = {'operation': 'ASSIGN', 'work_item_id': 'wi-103', 'assignee_id': 'mem-linh'}
    res, _, _ = run(_plan_policy(_opt_with(p, refs=('wi-103', 'wi-102'), members=['mem-linh']), f03=True))
    claim = res['claim']
    assert claim['work_item_refs'] == ['wi-103']           # wi-102 là evidence F03 (chưa đọc như Work Item trong run)
    assert set(claim['member_evidence']) == {'mem-linh'}
    keys = dependency_keys(claim)
    assert {'WI:wi-103', 'MEMBER:mem-linh', 'WORKLOAD:mem-linh', 'ROSTER'} <= set(keys)
    assert all(f'EVIDENCE:{e}' in keys for e in claim['member_evidence']['mem-linh'] if e != 'wi-103')
