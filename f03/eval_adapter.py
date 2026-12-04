"""Opt-in F03 Intelligence Eval adapter.

Builds the production F03 input store from the controlled eval fixture and calls
``recommend_assignees`` unchanged.  It never reads or writes Plane.  The runner
constructs this adapter only for the explicit ``--f03-real-model`` mode.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from shared.config import load_settings
from shared.models import RecommendAssigneesInput, WorkItemDraft

from .llm_client import LLMClient, make_ranker
from .recommend import F03Store, recommend_assignees


_STATE_GROUP = {
    "Backlog": "backlog", "Todo": "unstarted", "In Progress": "started",
    "Done": "completed", "Cancelled": "cancelled",
}


class ControlledRetrievalIndex:
    """Fixture-owned retrieval response behind the normal production boundary."""

    def __init__(self, case: Any, work_items: dict[str, dict]):
        self._case = case
        self._items = work_items

    def retrieve(self, project_id: str, member_id: str, query_text: str, *,
                 expected_hashes: dict[str, str], top_k: int = 5) -> dict:
        evidence = []
        for hit in self._case.retrieval_mock or []:
            item = self._items.get(hit.work_item_id)
            # Same post-filter invariants as LiveIndex: current project/member/row only.
            if (hit.project_id != project_id or item is None
                    or member_id not in (item.get("assignee_ids") or [])):
                continue
            if hit.member_id != member_id:
                continue
            evidence.append({"work_item_id": hit.work_item_id, "title": item.get("title", ""),
                             "excerpt": hit.snippet, "source": "semantic", "similarity": None})
        return {"evidence": evidence[:top_k], "backend": "eval_controlled_retrieval",
                "completeness": {"complete": True, "reason": "controlled eval fixture"},
                "limitations": []}


def store_from_case(case: Any) -> F03Store:
    members = {}
    member_meta = {}
    for member in case.members:
        members[member.member_id] = {
            "member_id": member.member_id, "display_name": member.display_name,
            "full_name": member.display_name, "role": member.role, "status": member.status,
            "eligible": member.eligible, "project_id": case.project_id,
            "fetched_at": case.evidence_snapshot_at.isoformat(),
        }
        member_meta[member.member_id] = {
            "plane_role": member.plane_role, "ineligible_reason": member.ineligible_reason,
            "leave": member.leave.model_dump(mode="json") if member.leave else None,
        }

    items: dict[str, dict] = {}
    item_meta: dict[str, dict] = {}
    completed: dict[str, int] = {mid: 0 for mid in case.eligible_member_ids()}
    for item in case.work_history:
        row = item.model_dump(mode="json")
        row.update(work_item_id=item.work_item_id, due_date=row.pop("target_date"),
                   updated_at=(item.completed_at.isoformat() + "T00:00:00Z" if item.completed_at else
                               case.evidence_snapshot_at.isoformat()),
                   created_at=case.evidence_snapshot_at.isoformat(),
                   label_ids=row.pop("labels"), state_group=_STATE_GROUP[item.state])
        row["priority"] = item.priority.strip().lower() if item.priority else None
        items[item.work_item_id] = row
        group = _STATE_GROUP[item.state]
        item_meta[item.work_item_id] = {"state_group": group}
        if group == "completed":
            for mid in item.assignee_ids:
                if mid in completed:
                    completed[mid] += 1

    profiles: dict[str, list[dict]] = {}
    for skill in case.skill_profiles:
        row = skill.model_dump(mode="json")
        row["evidence"] = []
        profiles.setdefault(skill.member_id, []).append(row)

    workload = {mid: value.model_dump(mode="json") for mid, value in case.workload.items()}
    extra = {mid: {"completed_count": completed.get(mid, 0), "remaining_hours": None}
             for mid in case.eligible_member_ids()}
    store = F03Store(
        project_id=case.project_id, members=members, member_meta=member_meta,
        skill_profiles=profiles, work_items=items, work_item_meta=item_meta,
        workload_by_member=workload, workload_extra=extra, unassigned_pool={},
        snapshot_at=case.evidence_snapshot_at.isoformat(), snapshot_version=case.dataset_version,
        db_path=Path("eval-fixture.sqlite3"), persist_dir=Path("eval-fixture-chroma"),
        snapshot_path=None, source="plane", data_complete=case.work_history_complete,
        limitations=([] if case.work_history_complete else
                     ["Lịch sử Work Item chưa đọc đủ theo fixture eval."]),
        read_status={"members_complete": True, "work_items_complete": case.work_history_complete},
    )
    store.live_index = ControlledRetrievalIndex(case, items)
    store.index_status = {"status": "COMPLETE", "fts": "COMPLETE", "chroma": "CONTROLLED"}
    return store


class F03RealModelEvalAdapter:
    """Real-model adapter; dependency injection is accepted only for offline contract tests."""

    def __init__(self, llm_client: LLMClient | None = None):
        if llm_client is None:
            from shared.config import llm_api_key_env, llm_provider_from_env

            key_env = llm_api_key_env(llm_provider_from_env())  # LLM_API_KEY (anthropic) | GEMINI_API_KEY (gemini)
            if not (os.getenv(key_env) or "").strip():
                raise RuntimeError(f"--f03-real-model requires {key_env}; refusing mock/no-output fallback")
            settings = load_settings()
            llm_client = make_ranker(model=settings.llm_model, prompt_version=settings.prompt_version,
                                     provider=settings.llm_provider)
        self.client = llm_client

    def predict(self, case: Any) -> dict[str, Any]:
        draft = case.work_item_draft
        inp = RecommendAssigneesInput(
            action_id=f"eval-{case.case_id}", request_id=f"eval-request-{case.case_id}",
            project_id=case.project_id,
            work_item_draft=WorkItemDraft(title=draft.title, description=draft.description,
                                          priority=draft.priority, due_date=draft.due_date),
        )
        diagnostics: dict[str, Any] = {}
        started = time.monotonic()
        rec = recommend_assignees(inp, store=store_from_case(case), llm_client=self.client,
                                  backend="auto", fallback_to_mock=False, diagnostics=diagnostics)
        result = rec.model_dump(mode="json")
        result["_eval_meta"] = {
            "latency_ms": round((time.monotonic() - started) * 1000),
            "input_tokens": getattr(self.client, "last_response_meta", {}).get("input_tokens"),
            "output_tokens": getattr(self.client, "last_response_meta", {}).get("output_tokens"),
            "model_version": rec.model_version, "prompt_version": rec.prompt_version,
            "diagnostics": diagnostics,
        }
        return result
