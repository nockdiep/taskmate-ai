"""F07-F03-001 — verify_recommendation theo đặc tả §5.7 (F07 kiểm dữ kiện, không chấm rationale)."""
from datetime import timedelta

import pytest

from f07_helpers import F03, NOW, OTHER, P, READ, SCOPE, member, snapshot
from shared.errors import RULE_ERROR_CODE, PolicyRuleId, default_retryable
from shared.models import Recommendation, SkillProfile
from validator.recommendation import verify_recommendation

ELIGIBLE = ['m-hung', 'm-ha', 'm-khoa']


def skill(sid, member, *, project=P, provenance='verified', skill_name='python'):
    return SkillProfile(skill_id=sid, member_id=member, project_id=project, skill=skill_name, level='ADVANCED',
                        updated_at=NOW, provenance=provenance)


PROFILES = [skill('sk-ha-1', 'm-ha'), skill('sk-khoa-1', 'm-khoa', provenance='self_reported'),
            skill('sk-hung-1', 'm-hung', provenance='seed_demo'), skill('sk-ha-foreign', 'm-ha', project=OTHER)]


def cand(member, rank, *, evidence=(), skills=(), limitations=(), rationale='Đã làm việc tương tự'):
    return {'member_id': member, 'display_name': member, 'rank': rank, 'fit_level': 'HIGH' if rank == 1 else 'MEDIUM',
            'rationale': rationale, 'skill_evidence_refs': list(skills), 'evidence_work_item_ids': list(evidence),
            'limitations': list(limitations),
            'workload_snapshot': {'open_count': 1, 'overdue_count': 0, 'due_soon_count': 0, 'as_of': NOW}}


def rec(**over):
    base = {
        'recommendation_id': 'rec-1', 'project_id': P, 'requirements': ['python'],
        'candidates': [cand('m-ha', 1, evidence=['wi-16'], skills=['sk-ha-1']),
                       cand('m-khoa', 2, evidence=['wi-17'], skills=['sk-khoa-1'],
                            limitations=['Kỹ năng do thành viên tự khai, chưa xác minh'])],
        'eligible_member_ids': list(ELIGIBLE), 'evaluated_member_ids': list(ELIGIBLE), 'data_complete': True,
        'retrieval_coverage': {'read_complete': True, 'members_with_evidence': 2, 'members_attempted': 3},
        'limitations': [], 'model_version': 'claude-sonnet-5-5', 'prompt_version': 'f03-v1',
        'embedding_model': 'intfloat/multilingual-e5-small', 'evidence_snapshot_at': NOW,
    }
    base.update(over)
    return base


def with_candidate(**kw):
    """Thay candidate đầu tiên."""
    c = cand('m-ha', 1, **{'evidence': ['wi-16'], 'skills': ['sk-ha-1'], **kw})
    return rec(candidates=[c])


PARTIAL = dict(evaluated_member_ids=['m-ha', 'm-khoa'], data_complete=False,
               limitations=['Chưa đọc được lịch sử của một thành viên'])

# (case_id, builder, snapshot kwargs, skill profiles, expected rule ids)
CASES = [
    # ------------------------------------------------------------------ PASS
    ('pass-full', lambda: rec(), {}, PROFILES, []),
    ('pass-model-object', lambda: Recommendation.model_validate(rec()), {}, PROFILES, []),
    ('pass-no-candidates', lambda: rec(candidates=[]), {}, PROFILES, []),
    ('pass-partial-with-limitations', lambda: rec(**PARTIAL), {}, PROFILES, []),
    ('pass-rationale-not-graded', lambda: with_candidate(rationale='lý do bất kỳ, F07 không chấm'), {}, PROFILES, []),
    ('pass-profiles-as-mapping', lambda: rec(), {}, {p.skill_id: p for p in PROFILES}, []),
    ('pass-three-candidates', lambda: rec(candidates=[
        cand('m-ha', 1), cand('m-khoa', 2), cand('m-hung', 3)]), {}, PROFILES, []),
    # ------------------------------------------------------------------ F03-001: eligible / evaluated
    ('f03-eligible-not-eligible', lambda: rec(eligible_member_ids=ELIGIBLE + ['m-off'],
                                              evaluated_member_ids=ELIGIBLE + ['m-off']), {}, PROFILES, [F03]),
    ('f03-eligible-removed', lambda: rec(eligible_member_ids=ELIGIBLE + ['m-left'],
                                         evaluated_member_ids=ELIGIBLE + ['m-left']), {}, PROFILES, [F03]),
    ('f03-eligible-foreign', lambda: rec(eligible_member_ids=ELIGIBLE + ['m-foreign'],
                                         evaluated_member_ids=ELIGIBLE + ['m-foreign']), {}, PROFILES, [F03]),
    ('f03-eligible-invented', lambda: rec(eligible_member_ids=ELIGIBLE + ['m-ghost'],
                                          evaluated_member_ids=ELIGIBLE + ['m-ghost']), {}, PROFILES, [F03]),
    ('f03-eligible-member-dropped', lambda: rec(eligible_member_ids=['m-ha', 'm-khoa'],
                                                evaluated_member_ids=['m-ha', 'm-khoa']), {}, PROFILES, [F03]),
    ('f03-evaluated-subset-claims-complete', lambda: rec(evaluated_member_ids=['m-ha', 'm-khoa']), {}, PROFILES, [F03]),
    ('f03-partial-without-limitations', lambda: rec(**{**PARTIAL, 'limitations': []}), {}, PROFILES, [F03]),
    ('f03-complete-but-retrieval-incomplete', lambda: rec(retrieval_coverage={
        'read_complete': False, 'members_with_evidence': 2, 'members_attempted': 3}), {}, PROFILES, [F03]),
    ('f03-candidate-not-evaluated', lambda: rec(**{**PARTIAL, 'candidates': [cand('m-hung', 1)]}), {}, PROFILES,
     [F03]),
    # ------------------------------------------------------------------ F03-001: rank / schema
    ('f03-rank-gap', lambda: rec(candidates=[cand('m-ha', 1), cand('m-khoa', 3)]), {}, PROFILES, [F03]),
    ('f03-rank-duplicate-member', lambda: rec(candidates=[cand('m-ha', 1), cand('m-ha', 2)]), {}, PROFILES, [F03]),
    ('f03-more-than-three', lambda: rec(candidates=[cand('m-ha', 1), cand('m-khoa', 2), cand('m-hung', 3),
                                                    cand('m-ha', 4)]), {}, PROFILES, [F03]),
    ('f03-fit-level-invalid', lambda: rec(candidates=[{**cand('m-ha', 1), 'fit_level': 'PERFECT'}]), {}, PROFILES,
     [F03]),
    ('f03-extra-field', lambda: rec(approved=True), {}, PROFILES, [F03]),
    ('f03-not-a-dict', lambda: 'rec', {}, PROFILES, [F03]),
    # ------------------------------------------------------------------ F03-001: evidence work item
    ('f03-evidence-missing', lambda: with_candidate(evidence=['wi-999']), {}, PROFILES, [F03]),
    ('f03-evidence-foreign', lambda: with_candidate(evidence=['wi-foreign']), {}, PROFILES, [F03]),
    ('f03-evidence-not-assigned', lambda: with_candidate(evidence=['wi-17']), {}, PROFILES, [F03]),
    ('f03-evidence-unassigned-item', lambda: with_candidate(evidence=['wi-18']), {}, PROFILES, [F03]),
    # ------------------------------------------------------------------ F03-001: skill refs / provenance
    ('f03-skill-unknown', lambda: with_candidate(skills=['sk-none']), {}, PROFILES, [F03]),
    ('f03-skill-other-member', lambda: with_candidate(skills=['sk-khoa-1'], limitations=['tự khai']), {}, PROFILES,
     [F03]),
    ('f03-skill-other-project', lambda: with_candidate(skills=['sk-ha-foreign']), {}, PROFILES, [F03]),
    ('f03-self-reported-presented-as-verified', lambda: rec(candidates=[cand('m-khoa', 1, evidence=['wi-17'],
                                                                             skills=['sk-khoa-1'])]),
     {}, PROFILES, [F03]),
    ('f03-seed-demo-without-limitation', lambda: rec(candidates=[cand('m-hung', 1, skills=['sk-hung-1'])]), {},
     PROFILES, [F03]),
    ('f03-store-conflict-upgrade', lambda: rec(candidates=[cand('m-khoa', 1, skills=['sk-khoa-1'])]), {},
     PROFILES + [skill('sk-khoa-1', 'm-khoa', provenance='verified')], [F03]),
    ('f03-snapshot-in-future', lambda: rec(evidence_snapshot_at=NOW + timedelta(days=1)), {}, PROFILES, [F03]),
    # ------------------------------------------------------------------ SCOPE / READ
    ('scope-project-other', lambda: rec(project_id=OTHER), {}, PROFILES, [SCOPE]),
    ('read-members-incomplete-claims-complete', lambda: rec(), {'members_complete': False}, PROFILES, [READ]),
    ('read-work-item-unknown', lambda: with_candidate(evidence=['wi-999']), {'wi_complete': False}, PROFILES, [READ]),
]


@pytest.mark.parametrize('case_id,build,snap_kw,profiles,expected', CASES, ids=[c[0] for c in CASES])
def test_verify_recommendation_cases(case_id, build, snap_kw, profiles, expected):
    res = verify_recommendation(build(), action_id='act-1', revision=2, snapshot=snapshot(**snap_kw),
                                skill_profiles=profiles, now=NOW)
    assert res.policy_rule_ids == expected, [e.model_dump() for e in res.errors]
    assert res.passed == (not expected) and res.action_id == 'act-1' and res.revision == 2
    for e in res.errors:
        assert e.code == RULE_ERROR_CODE[PolicyRuleId(e.policy_rule_id)]
        assert e.retryable == default_retryable(e.code)
        assert 'm-' not in e.safe_message and 'wi-' not in e.safe_message


def test_every_f03_case_family_has_pass_and_fail():
    rules = {r for c in CASES for r in c[4]}
    assert F03 in rules and any(not c[4] for c in CASES)


def test_prebuilt_object_bypassing_validation_is_reparsed():
    good = Recommendation.model_validate(rec())
    bad = Recommendation.model_construct(**{**dict(good), 'evaluated_member_ids': ['m-ha']})  # bỏ qua validator
    res = verify_recommendation(bad, action_id='act-1', revision=1, snapshot=snapshot(), skill_profiles=PROFILES,
                                now=NOW)
    assert res.policy_rule_ids == [F03]
    assert any('all eligible members evaluated' in r for r in res.errors[0].details['reasons'])


def test_multiple_problems_are_all_reported():
    r = rec(project_id=OTHER, candidates=[cand('m-ha', 1, evidence=['wi-17', 'wi-999'], skills=['sk-none'])],
            evidence_snapshot_at=NOW + timedelta(hours=2))
    res = verify_recommendation(r, action_id='act-1', revision=1, snapshot=snapshot(), skill_profiles=PROFILES,
                                now=NOW)
    assert res.policy_rule_ids == [F03, SCOPE]
    fields = [e.details.get('field') for e in res.errors]
    assert 'candidates[0].evidence_work_item_ids[0]' in fields and 'candidates[0].evidence_work_item_ids[1]' in fields
    assert 'candidates[0].skill_evidence_refs[0]' in fields and 'evidence_snapshot_at' in fields

@pytest.mark.parametrize('change', [{'status': 'removed'}, {'eligible': False}])
@pytest.mark.parametrize('reverse', [False, True])
def test_omitted_member_with_conflicting_eligibility_is_unknown(change, reverse):
    snap = snapshot()
    rows = [member('m-extra'), member('m-extra', **change)]
    snap.list_members().items.extend(reversed(rows) if reverse else rows)
    res = verify_recommendation(rec(), action_id='act-1', revision=1, snapshot=snap, skill_profiles=PROFILES, now=NOW)
    assert not res.passed and res.policy_rule_ids == [READ]
    assert res.errors[0].details == {'field': 'eligible_member_ids', 'source': 'members'}


def test_foreign_conflict_does_not_affect_local_pool():
    snap = snapshot()
    snap.list_members().items.extend([member('m-extra', project=OTHER), member('m-extra', project=OTHER, eligible=False)])
    res = verify_recommendation(rec(), action_id='act-1', revision=1, snapshot=snap, skill_profiles=PROFILES, now=NOW)
    assert res.passed
