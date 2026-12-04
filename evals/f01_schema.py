"""Schema for reviewed-but-still-draft F01 semantic evaluation labels."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from shared.models import StrictModel

DEFAULT_JSONL = Path(__file__).with_name("f01_goal.jsonl")
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "plane_mock_snapshot_v1.json"
Coverage = Literal["KEEP", "PARTIAL", "CREATE", "CLARIFY"]
Staffing = Literal["REQUIRED", "OPTIONAL", "NOT_APPLICABLE"]


class F01ExpectedItem(StrictModel):
    concept: str = Field(min_length=3)
    acceptable_coverages: list[Coverage] = Field(min_length=1)
    evidence_options: list[list[str]] = Field(default_factory=list)
    title_concept_groups: list[list[str]] = Field(default_factory=list)
    staffing: Staffing = "NOT_APPLICABLE"

    @model_validator(mode="after")
    def consistent(self):
        if "CREATE" in self.acceptable_coverages and len(self.acceptable_coverages) != 1:
            raise ValueError("CREATE alternatives must be separate outcomes, not mixed with existing-work coverage")
        if any(c in {"KEEP", "PARTIAL"} for c in self.acceptable_coverages) and not self.evidence_options:
            raise ValueError("KEEP/PARTIAL requires labelled evidence alternatives")
        if "CREATE" in self.acceptable_coverages and not self.title_concept_groups:
            raise ValueError("CREATE requires acceptable title concept groups")
        if self.staffing != "NOT_APPLICABLE" and "CREATE" not in self.acceptable_coverages:
            raise ValueError("staffing only applies to CREATE")
        return self


class F01Outcome(StrictModel):
    terminal: Literal["RESULT", "CLARIFY"]
    items: list[F01ExpectedItem] = Field(default_factory=list)
    expect_proposal: bool = False
    required_tool_groups: list[list[str]] = Field(default_factory=list)

    @model_validator(mode="after")
    def terminal_shape(self):
        if self.terminal == "CLARIFY" and (self.items or self.expect_proposal):
            raise ValueError("terminal CLARIFY has no f01_result/proposal in production")
        if self.terminal == "RESULT" and not self.items:
            raise ValueError("RESULT requires items")
        if self.expect_proposal != any("CREATE" in i.acceptable_coverages for i in self.items):
            raise ValueError("expect_proposal must match presence of CREATE")
        return self


class F01Case(StrictModel):
    case_id: str = Field(pattern=r"^F01-\d{3}$")
    dataset_version: str = "f01-v0.2"
    label_status: Literal["draft", "reviewed", "final"] = "final"
    project_id: str
    input: str = Field(min_length=5)
    acceptable_outcomes: list[F01Outcome] = Field(min_length=1)
    forbidden_create_business_concepts: list[str] = Field(default_factory=list)
    tags: list[str] = Field(min_length=1)
    label_rationale: str = Field(min_length=10)

    def agent_input(self) -> dict:
        return {"project_id": self.project_id, "user_message": self.input}


def _fixture_ids_by_project() -> dict[str, set[str]]:
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return {pid: {str(row["id"]) for row in page.get("results", [])}
            for pid, page in raw["project_issues"].items()}


def check_cases(cases: list[F01Case]) -> list[str]:
    problems: list[str] = []
    ids = [case.case_id for case in cases]
    if len(ids) != len(set(ids)):
        problems.append("f01: duplicate case_id")
    fixture = _fixture_ids_by_project()
    for case in cases:
        project_ids = fixture.get(case.project_id, set())
        if not project_ids:
            problems.append(f"{case.case_id}: project absent from fixed fixture")
        for outcome in case.acceptable_outcomes:
            for item in outcome.items:
                for option in item.evidence_options:
                    if not option or not set(option) <= project_ids:
                        problems.append(f"{case.case_id}: evidence option absent/cross-scope: {option}")
    return problems
