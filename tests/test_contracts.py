from datetime import datetime, timezone
import pytest
from pydantic import ValidationError
from shared.contracts import WorkCandidate, ToolResult
from shared.models import WorkItemDraft
NOW=datetime(2026,11,19,tzinfo=timezone.utc)
def test_work_candidate():
    c=WorkCandidate(candidate_id='c1',project_id='p1',draft=WorkItemDraft(title='Task'))
    assert c.candidate_id=='c1'
def test_tool_result_success():
    r=ToolResult[list[str]](tool_name='list_members',call_id='call1',status='SUCCESS',data=['m1'],read_complete=True,observed_at=NOW)
    assert r.data==['m1']
def test_incomplete_read_cannot_claim_success():
    with pytest.raises(ValidationError):
        ToolResult[list[str]](tool_name='list_members',call_id='call1',status='SUCCESS',read_complete=False,observed_at=NOW)
def test_error_requires_code():
    with pytest.raises(ValidationError):
        ToolResult[list[str]](tool_name='list_members',call_id='call1',status='ERROR',read_complete=False,observed_at=NOW)
