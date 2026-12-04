
import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["baseline", "pool", "cache_sync"], default="baseline")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--confirm-live", action="store_true")
    args = parser.parse_args()

    if not args.confirm_live:
        print("DRY RUN: no network calls")
        return 0

    if not 1 <= args.repeat <= 10:
        raise ValueError("repeat must be between 1 and 10")

    from shared.config import load_dotenv, PLANE_MCP_PIN
    load_dotenv()
    os.environ.setdefault("PLANE_MCP_SERVER_VERSION", PLANE_MCP_PIN)

    if os.environ["PLANE_MCP_SERVER_VERSION"] != PLANE_MCP_PIN:
        raise ValueError("MCP version does not match pinned version")


    os.environ.update({
        "TASKMATE_PLANE_MODE": "live",
        "TASKMATE_WORKSPACE_MODE": "1",
        "TASKMATE_ROLE_SOURCE": "plane",
        "USE_MOCK_PLANE": "false",
        "TASKMATE_CACHE_ENABLED": ("true" if args.mode == "cache_sync" else "false"),
        "TASKMATE_SYNC_ENABLED": "false",
        "TASKMATE_PROACTIVE_ENABLED": "false",
        "TASKMATE_PLANNING_ENABLED": "false",
        "TASKMATE_HTTP_POOL_ENABLED": (
            "true" if args.mode == "pool" else "false"
        ),
        "TASKMATE_F03": "off",
        "LLM_PROVIDER": "anthropic",
        "LLM_MODEL": "claude-sonnet-5-5",
        "LLM_API_KEY": "",
        "GEMINI_API_KEY": "",
        "ANTHROPIC_API_KEY": "",
        "GOOGLE_API_KEY": "",
    })

    os.environ.pop("PLANE_WRITE_TOKEN", None)

    from ui.agent_backend import AgentBackend

    report = {
        "mode": args.mode,
        "repeat": args.repeat,
        "measurements": [],
    }

    def measure(name, fn):
        started = time.perf_counter()
        try:
            result = fn()
        except Exception as exc:
            report["measurements"].append({
                "step": name,
                "ms": round((time.perf_counter() - started) * 1000),
                "ok": False,
                "error": type(exc).__name__,
            })
            raise

        ms = round((time.perf_counter() - started) * 1000)
        report["measurements"].append({
            "step": name, "ms": ms, "ok": True,
        })
        print(f"{name}: {ms / 1000:.2f}s", flush=True)
        return result

    backend = None

    try:
        with tempfile.TemporaryDirectory(
            prefix="taskmate-benchmark-",
            ignore_cleanup_errors=True,
        ) as temp:
            os.environ["TASKMATE_UI_DATA_DIR"] = temp

            backend = measure(
                "backend_start",
                AgentBackend.from_env,
            )

            try:
                assert backend.plane_live
                assert not backend.llm_configured
                assert backend.runtime.executor is None

                options = measure(
                    "login_options",
                    backend.list_login_members,
                )

                if not options.names_verified or options.error:
                    raise RuntimeError("LOGIN_OPTIONS_INCOMPLETE")

                if not options.members:
                    raise RuntimeError("NO_LOGIN_MEMBERS")

                for i, member in enumerate(options.members, 1):
                    print(f"{i}. {member.full_name}")

                index = int(input("Select your member number: "))
                if not 1 <= index <= len(options.members):
                    raise ValueError("Invalid member number")

                member = options.members[index - 1]

                if args.mode == "cache_sync":
                    v3 = backend.v3
                    assert v3.gateway is not None
                    assert v3.sync_service is not None
                    assert v3.sync_worker is None

                    cold_token, cold = measure(
                        "cold_login_with_overview",
                        lambda: backend.login_member_with_overview(member.member_id),
                    )
                    try:
                        if cold.unverified or cold.directory_error or not cold.names_complete:
                            raise RuntimeError("COLD_OVERVIEW_INCOMPLETE")
                        if not cold.entries:
                            raise RuntimeError("NO_ACCESSIBLE_PROJECTS")

                        pids = sorted(e.project.project_id for e in cold.entries)

                        report["cold_cache_stats"] = dict(v3.gateway.stats)

                        service = v3.sync_service
                        original_projects = service.project_ids
                        service.project_ids = lambda: pids

                        try:
                            outcomes = measure(
                                "initial_full_sync",
                                service.run_cycle,
                            )
                        finally:
                            service.project_ids = original_projects

                        report["sync_outcomes"] = [
                            {
                                "status": o.status,
                                "mode": o.mode,
                                "duration_ms": o.duration_ms,
                                "entity_counts": o.entity_counts,
                                "error_code": o.error_code,
                            }
                            for o in outcomes
                        ]

                        if {o.project_id for o in outcomes if o.status == "PUBLISHED"} != set(pids):
                            raise RuntimeError("SYNC_INCOMPLETE")

                        for pid in pids:
                            for kind in ("MEMBER", "WORK_ITEM", "STATE", "CYCLE", "LABEL"):
                                _, info = v3.sync_store.entities(
                                    v3.workspace, pid, kind
                                )
                                if info is None:
                                    raise RuntimeError("SNAPSHOT_KIND_MISSING")

                        report["warm_cache_start"] = dict(v3.gateway.stats)
                    finally:
                        backend.logout_member(cold_token)

                for i in range(1, args.repeat + 1):
                    token, overview = measure(
                        f"login_with_overview_{i}",
                        lambda: backend.login_member_with_overview(
                            member.member_id
                        ),
                    )

                    try:
                        if overview.unverified or overview.directory_error or not overview.names_complete:
                            raise RuntimeError("OVERVIEW_INCOMPLETE")

                        if not overview.entries:
                            raise RuntimeError("NO_ACCESSIBLE_PROJECTS")

                        report["project_count"] = len(overview.entries)

                        fresh = measure(
                            f"workspace_dashboard_{i}",
                            lambda: backend.workspace_overview_views(token),
                        )

                        if fresh.unverified or fresh.directory_error or not fresh.names_complete:
                            report["dashboard_failure"] = {
                                "iteration": i,
                                "unverified_count": len(fresh.unverified),
                                "directory_error": bool(fresh.directory_error),
                                "names_complete": fresh.names_complete,
                                "verified_project_count": len(fresh.entries),
                            }
                            report["measurements"][-1]["ok"] = False
                            raise RuntimeError("DASHBOARD_INCOMPLETE")

                        pid = sorted(
                            e.project.project_id
                            for e in overview.entries
                        )[0]

                        project_token = measure(
                            f"select_project_{i}",
                            lambda: backend.select_project(token, pid),
                        )

                        measure(
                            f"work_items_{i}",
                            lambda: backend.get_work_items_view(project_token),
                        )

                    finally:
                        backend.logout_member(token)

            finally:
                if args.mode == "cache_sync" and backend.v3.gateway is not None:
                    report["cache_stats"] = dict(backend.v3.gateway.stats)
                    before = report.get("warm_cache_start")
                    if before is not None:
                        report["warm_cache_delta"] = {
                            k: v - before[k]
                            for k, v in backend.v3.gateway.stats.items()
                        }
                backend.close()

        report["status"] = "COMPLETED"

    except Exception as exc:
        report["status"] = "FAILED"
        report["error"] = type(exc).__name__
        print("FAILED:", type(exc).__name__)
        import traceback
        traceback.print_exc()

    finally:
        out = Path("data/benchmarks")
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"{args.mode}_{time.time_ns()}.json"
        path.write_text(
            json.dumps(report, indent=2),
            encoding="utf-8",
        )
        print(json.dumps(report, indent=2))
        print("Report:", path)

    return 0 if report["status"] == "COMPLETED" else 1

if __name__ == "__main__":
    raise SystemExit(main())
