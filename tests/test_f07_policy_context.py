"""F07 policy registry + AuthenticatedActorContext + PlaneReadSnapshot."""
from dataclasses import FrozenInstanceError
from datetime import datetime

import pytest

from f07_helpers import NOW, P, SCHEMA, SCOPE, page, snapshot, wi
from shared.errors import RULE_ERROR_CODE, PolicyRuleId, default_retryable
from shared.models import ApproverRole, ContractError, ValidationResult
from validator.context import (
    AuthenticatedActorContext,
    InMemoryPlaneSnapshot,
    LegacySnapshotView,
    PlaneReadSnapshot,
    normalize_plane_role,
)
from validator.policy import MESSAGES, POLICY_RULES, POLICY_VERSION, build_result, rule_error


# ---------------------------------------------------------------------- policy

def test_policy_version():
    assert POLICY_VERSION == 'f07-v0.1'


@pytest.mark.parametrize('rule', list(PolicyRuleId))
def test_registry_covers_every_rule_with_shared_code_and_retryable(rule):
    spec = POLICY_RULES[rule]
    assert spec.code == RULE_ERROR_CODE[rule]
    assert spec.retryable == default_retryable(spec.code)
    assert spec.description


@pytest.mark.parametrize('rule,key', [(PolicyRuleId.SCOPE_001, 'project_mismatch'),
                                      (PolicyRuleId.READ_001, 'read_incomplete'),
                                      (PolicyRuleId.ROLE_001, 'role_insufficient')])
def test_rule_error_is_contract_error_with_rule_id(rule, key):
    e = rule_error(rule, key, field='x')
    assert isinstance(e, ContractError)
    assert e.policy_rule_id == rule.value and e.code == RULE_ERROR_CODE[rule]
    assert e.retryable == default_retryable(e.code) and e.safe_message == MESSAGES[key]
    assert e.details == {'field': 'x'}


def test_messages_are_vietnamese_and_do_not_interpolate_ids():
    for msg in MESSAGES.values():
        assert msg.strip() and '{' not in msg
        assert any(ch in msg for ch in 'ăâđêôơưáàảãạéèẻẽẹíìỉĩịóòỏõọúùủũụýỳỷỹỵ'), msg


def test_build_result_sorts_and_dedupes_rule_ids():
    errs = [rule_error(PolicyRuleId.SCOPE_001, 'project_mismatch', field='project_id'),
            rule_error(PolicyRuleId.SCHEMA_001, 'hash_mismatch', field='payload_hash'),
            rule_error(PolicyRuleId.SCOPE_001, 'project_mismatch', field='project_id'),  # trùng y hệt → bỏ
            rule_error(PolicyRuleId.SCOPE_001, 'ref_not_in_project', field='payload.cycle_id')]
    res = build_result(action_id='a', revision=1, errors=errs, checked_at=NOW)
    assert isinstance(res, ValidationResult) and not res.passed
    assert res.policy_rule_ids == [SCHEMA, SCOPE]
    assert len(res.errors) == 3


def test_build_result_passes_without_errors():
    res = build_result(action_id='a', revision=2, errors=[], checked_at=NOW)
    assert res.passed and res.policy_rule_ids == [] and res.revision == 2


# ---------------------------------------------------------------------- AuthenticatedActorContext

def _ctx(**kw):
    base = dict(actor_id='u-1', project_id=P, plane_member_id='m-ha', taskmate_role=ApproverRole.MEMBER,
                plane_role='member', authenticated_at=NOW)
    base.update(kw)
    return AuthenticatedActorContext(**base)


def test_context_is_frozen_and_from_server_session():
    c = _ctx()
    assert c.source == 'server_session' and c.plane_can_write
    with pytest.raises(FrozenInstanceError):
        c.plane_member_id = 'm-hung'  # type: ignore[misc]


@pytest.mark.parametrize('kw', [{'source': 'client'}, {'actor_id': ''}, {'plane_member_id': '  '},
                                {'authenticated_at': datetime(2026, 11, 20)}, {'taskmate_role': 'ADMIN'}])
def test_context_rejects_untrusted_or_invalid_values(kw):
    with pytest.raises(ValueError):
        _ctx(**kw)


@pytest.mark.parametrize('value,expected', [('admin', 'admin'), (20, 'admin'), ('Member', 'member'), (15, 'member'),
                                            ('guest', 'guest'), (5, 'guest'), ('viewer', 'guest'), (10, 'guest'),
                                            ('superuser', 'unknown'), (None, 'unknown'), (True, 'unknown')])
def test_plane_role_normalization_fails_closed(value, expected):
    assert normalize_plane_role(value) == expected
    assert _ctx(plane_role=value).plane_can_write == (expected in ('admin', 'member'))


# ---------------------------------------------------------------------- snapshot

def test_in_memory_snapshot_satisfies_new_protocol():
    s = snapshot()
    assert isinstance(s, PlaneReadSnapshot)
    assert s.list_members().complete and [r.id for r in s.list_cycles().items] == ['c-s12', 'c-foreign']
    assert [r.id for r in s.list_states().items] == ['s-todo']
    assert s.get_work_item('wi-16').status == 'FOUND'


def test_search_work_items_filters_project_and_keeps_completeness():
    s = snapshot()
    hits = s.search_work_items('thanh TOÁN')
    assert [w.work_item_id for w in hits.items] == ['wi-17'] and hits.complete
    assert 'wi-foreign' not in [w.work_item_id for w in s.search_work_items().items]
    assert not snapshot(wi_complete=False).search_work_items('x').complete


def test_missing_lists_are_not_read_rather_than_empty():
    s = InMemoryPlaneSnapshot(P)
    assert not s.list_members().complete and not s.search_work_items().complete
    assert s.get_work_item('wi-16').status == 'UNKNOWN'


def test_legacy_view_maps_new_protocol():
    class OnlyNew:
        project_id = P
        def list_members(self): return page([])
        def list_cycles(self): return page([])
        def list_labels(self): return page([], complete=False)
        def list_states(self): return page([])
        def get_work_item(self, wid): return snapshot().get_work_item(wid)
        def search_work_items(self, query=None): return page([wi('wi-16')])
    v = LegacySnapshotView(OnlyNew())
    assert v.project_id == P and not v.refs('LABEL').complete and v.members().complete
    assert v.get_work_item('wi-16').status == 'FOUND'


def test_readme_rule_table_matches_shared_error_codes():
    import pathlib
    import re
    text = pathlib.Path('validator/README.md').read_text(encoding='utf-8')
    rows = dict(re.findall(r'^\| (F07-[A-Z0-9]+-\d{3}) \| ([A-Z_]+) \|', text, flags=re.M))
    assert set(rows) == {r.value for r in PolicyRuleId}
    for rule in PolicyRuleId:
        assert rows[rule.value] == RULE_ERROR_CODE[rule].value, rule
