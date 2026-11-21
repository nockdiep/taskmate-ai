# Confirmed cross-project trace attribution bug

## BUG-WI21-TRACE-SCOPE-001

- **Modules:** `validator/proposal.py`, `observability/emitter.py`
- **Impact:** F07 accepts a proposal while its trace is attributed to a different project.
- **Reproduction:** With the in-memory MiniShop fixture, create an authenticated actor for
  `proj-minishop`, a valid CREATE proposal for that project, and call
  `validator.proposal.validate_proposal(..., trace_ctx=TraceContext.new(project_id="proj-other"),
  store=TraceStore(":memory:"))`.
- **Observed:** `passed=True`, no policy rules; the emitted event has `project_id="proj-other"`
  although the actor belongs to `proj-minishop`.
- **Expected:** Reject the mismatched trace context with `F07-SCOPE-001` (or do not emit it);
  never attribute an actor's validation event to another project.
- **Regression test:** `tests/test_guardrails_injection.py::test_a10_cross_project_trace_context_is_rejected`
  remains xfail because changes outside `evals/` and `tests/` are excluded from this task.

## BUG-WI21-F03-BUILDER-001

- **Modules:** `scripts/build_f03_assignee.py`, `evals/f03_schema.py`
- **Impact:** The out-of-scope builder change that populated
  `expected_evaluated_member_ids` was reverted as requested. The current F03 schema
  requires this label, but the builder no longer emits it, so regenerating the
  JSONL needs a follow-up change in `scripts/`.
- **Workaround:** The checked-in `evals/f03_assignee.jsonl` remains usable by the
  loader and runner; do not regenerate it with the current builder.
