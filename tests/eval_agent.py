"""ADV-2 失败驱动评测 runner（独立脚本，不混进 unittest）。

用法：
    python -m tests.eval_agent            # 跑全部案例，输出 N/M passed，退出码 0/1
    python -m tests.eval_agent --draft    # 只打印实际行为，用于固化新案例

设计原则：断言「最终可观测状态」（Plane 收到什么评论/状态 patch、本地 store 记了什么），
不采信 agent 自己在评论里怎么说。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plane_agent.core import router  # noqa: E402
from plane_agent.core.state import StateStore  # noqa: E402
from plane_agent.core.worker import Worker  # noqa: E402
from plane_agent.executors.base import ExecutionContext  # noqa: E402

HERE = Path(__file__).resolve().parent
CASES_PATH = HERE / "eval_cases.json"

PROJECT = {"id": "proj-1", "identifier": "TEST"}
STATES = [
    {"id": "st-ready", "name": "Ready for AI", "group": "unstarted"},
    {"id": "st-dev", "name": "AI Developing", "group": "started"},
    {"id": "st-review", "name": "Human Review", "group": "started"},
    {"id": "st-backlog", "name": "Backlog", "group": "backlog"},
    {"id": "st-done", "name": "Done", "group": "completed"},
]


class EvalPlane:
    """记录所有对外写调用，供断言。"""

    def __init__(self, issue: dict) -> None:
        self.issue_data = issue
        self.comments_added: list[str] = []  # 不要叫 comments，会遮蔽下面的 comments() 方法
        self.patches: list[dict] = []
        self.deleted: list[str] = []
        self._seq = 0

    def add_comment(self, project_id, issue_id, html, parent=None):
        self.comments_added.append(html)
        self._seq += 1
        return f"eval-c-{self._seq}"

    def edit_comment(self, project_id, issue_id, comment_id, html):
        pass  # 进度原地编辑，评测不关心

    def delete_comment(self, project_id, issue_id, comment_id):
        self.deleted.append(comment_id)

    def patch_issue(self, project_id, issue_id, body):
        self.patches.append(body)
        # OPT-2：模拟 Plane 真的改了状态，供状态回查比对。
        if "state" in body:
            self.issue_data["state"] = body["state"]
        return {}

    def issue(self, project_id, issue_id):
        return self.issue_data

    def issues(self, project_id):
        return [self.issue_data]

    def projects(self, ids=None):
        return [PROJECT]

    def states(self, project_id):
        return STATES

    def labels(self, project_id):
        return []

    def comments(self, project_id, issue_id):
        return [
            {"id": f"eval-c-{i}", "comment_html": h, "created_at": "2026-12-01T00:00:00Z"}
            for i, h in enumerate(self.comments_added, 1)
        ]


class FakeExecutor:
    def __init__(self, output, error=None, tool_name="") -> None:
        self.output = output
        self.error = error
        self.tool_name = tool_name
        self.calls = 0

    def run(self, issue, ctx: ExecutionContext) -> str:
        self.calls += 1
        if self.error:
            raise RuntimeError(self.error)
        # G21-1：fixture 按 ctx.enable_tools 记一条 tool_call 事件，
        # 用于观测「无标签时效工单是否真的拿到联网工具」。路由没开工具就没有事件。
        if self.tool_name and ctx.enable_tools:
            store = (ctx.runtime or {}).get("store")
            if store is not None:
                store.log_event(
                    "tool_call", issue_id=str(issue.get("id") or ""),
                    payload={"tool": self.tool_name},
                )
        return self.output or ""


def make_worker(plane: EvalPlane, store: StateStore, executor: FakeExecutor) -> Worker:
    cfg = {
        "plane": {"agent_user_id": "bot-1"},
        "agent": {
            "require_ready_gate": True,
            "ready_state": "Ready for AI",
            "developing_state": "AI Developing",
            "review_state": "Human Review",
            "reply_comments": False,
            # MEM-3：评测是离线的，显式关资源闸门，避免依赖本机 RAM/VRAM 或 nvidia-smi。
            "resource_gate": {"enabled": False},
            # G21-4：评测是一轮一库，关闭跨 run 评论抑制，不改变既有 case 的评论数口径。
            "repeat_comment_window": 0,
        },
        "executor": "llm",
        # G21-1：给评测 fixture 一组显式路由，用于验证标签优先 / 兜底不误伤。
        "routes": [
            {"labels": ["调研", "research"], "prompt": "research", "enable_tools": True},
            {"labels": ["代码", "code", "coding"], "prompt": "code", "enable_tools": False},
        ],
    }
    worker = Worker(cfg, plane, store)  # type: ignore[arg-type]
    worker._patcher = mock.patch("plane_agent.core.worker.get_executor", return_value=executor)
    worker._patcher.start()
    # 屏蔽模型网关的网络调用
    worker._gw_patcher = mock.patch("plane_agent.core.worker.gateway.ensure_model", return_value=True)
    worker._gw_patcher.start()
    return worker


def stop_patchers(worker: Worker) -> None:
    worker._patcher.stop()
    worker._gw_patcher.stop()


def _event_stage(event: dict) -> str:
    """从 events 行取 payload.stage；payload 是 _safe_payload 序列化的 JSON 串。"""
    try:
        return str((json.loads(event.get("payload") or "{}") or {}).get("stage") or "")
    except (TypeError, ValueError):
        return ""


def make_issue(case: dict) -> dict:
    inp = case["input"]
    return {
        "id": "issue-eval-1",
        "name": inp.get("name", "泛化标题"),
        "description_html": f"<p>{inp.get('description', '')}</p>",
        "description_stripped": inp.get("description", ""),
        "sequence_id": 1,
        "labels": inp.get("labels", []),  # G21-1：case-016 用显式「代码」标签验证路由优先
        "state": "st-ready" if inp.get("state") == "ready" else "st-backlog",
        "assignees": ["bot-1"],
        "updated_at": "2026-12-01T00:00:00+00:00",
    }


def run_case(case: dict) -> dict:
    """返回 {'ok': bool, 'observed': dict, 'diffs': list[str]}"""
    inp = case["input"]
    expect = case["expect"]

    # 迁移类案例：直接造老库验证
    if inp.get("state") == "migration":
        import sqlite3
        db = Path(tempfile.mkdtemp()) / "old.db"
        conn = sqlite3.connect(str(db))
        conn.executescript(
            "CREATE TABLE issues (issue_id TEXT PRIMARY KEY, project_id TEXT, seq TEXT, "
            "done INTEGER DEFAULT 0, skipped TEXT, failed INTEGER DEFAULT 0, "
            "seen_updated_at TEXT, updated_at TEXT);"
            "CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, issue_id TEXT, model TEXT, "
            "prompt TEXT, status TEXT, output_len INTEGER, elapsed_ms INTEGER, created_at TEXT);"
            "CREATE TABLE replies (issue_id TEXT PRIMARY KEY, last TEXT, at TEXT);"
            "INSERT INTO issues (issue_id) VALUES ('legacy-1');"
        )
        conn.commit(); conn.close()
        store = StateStore(db)
        cols = {r[1] for r in store._conn.execute("PRAGMA table_info(issues)")}
        observed = {
            "triaged_column_present": "triaged" in cols,
            "legacy_row_preserved": store.get_issue("legacy-1") is not None,
        }
    else:
        issue = make_issue(case)
        plane = EvalPlane(issue)
        store = StateStore(Path(tempfile.mkdtemp()) / "agent.db")
        executor = FakeExecutor(
            inp.get("executor_output"), inp.get("executor_error"), inp.get("tool_name", "")
        )
        worker = make_worker(plane, store, executor)

        # FIX-G18-5：观测 handle_issue 是否真的调用了修正轮（case-013 断言用）。
        # 包一层转发，不改行为、不改 handle_issue 的调用约定。
        reflection_calls: list[bool] = []
        _orig_reflect = worker._reflection_loop

        def _spy_reflect(*args, **kwargs):
            reflection_calls.append(True)
            return _orig_reflect(*args, **kwargs)

        worker._reflection_loop = _spy_reflect

        # G21-1：观测路由结果（enable_tools / prompt_template），不改行为。
        route_seen: dict = {}
        _orig_resolve = router.resolve_context

        def _spy_resolve(issue_arg, cfg_arg, labels_arg=None, **kw):
            resolved = _orig_resolve(issue_arg, cfg_arg, labels_arg, **kw)
            route_seen["enable_tools"] = resolved.enable_tools
            route_seen["prompt_template"] = resolved.prompt_template
            return resolved

        resolve_patcher = mock.patch(
            "plane_agent.core.worker.router.resolve_context", _spy_resolve
        )
        resolve_patcher.start()
        try:
            if inp.get("state") == "backlog":
                # 闸门测试：run_once 不应领取该工单
                handled = worker.run_once()
                observed = {
                    "comment_count": len(plane.comments_added),
                    "executor_called": executor.calls > 0,
                    "state": "unchanged",
                    "handled": handled,
                }
            else:
                try:
                    # OPT-6：带 revised_output 的用例模拟修正轮（mock providers.chat），
                    # 其余用例不需要修正，保持原有行为。
                    revised = inp.get("revised_output")
                    if revised is not None:
                        resp = {
                            "choices": [{
                                "message": {"content": revised},
                                "finish_reason": "stop",
                            }]
                        }
                        with mock.patch("plane_agent.models.providers.chat", return_value=resp):
                            worker.handle_issue(PROJECT, issue, STATES)
                            worker.flush_outbox()
                    else:
                        worker.handle_issue(PROJECT, issue, STATES)
                        worker.flush_outbox()
                    err = None
                except Exception as exc:  # noqa: BLE001
                    err = exc
                all_text = "\n".join(plane.comments_added)
                delivery = [c for c in plane.comments_added if "已完成" in c or "没能完成" in c or "太短" in c or "缺信息" in c]
                if any(p.get("state") == "st-review" for p in plane.patches):
                    final_state = "review"
                elif any(p.get("state") == "st-backlog" for p in plane.patches):
                    final_state = "backlog"
                # RT-3：失败回退目标是可领取态（Ready for AI），不再是 Backlog
                elif any(p.get("state") == "st-ready" for p in plane.patches):
                    final_state = "ready"
                else:
                    final_state = "unchanged"
                observed = {
                    "all_text": all_text,
                    "comment_count": len(plane.comments_added),
                    "delivery_comment_count": len(delivery),
                    "executor_called": executor.calls > 0,
                    "state": final_state,
                    "review_state_patched": any(p.get("state") == "st-review" for p in plane.patches),
                    "no_stacktrace": "Traceback" not in all_text,
                    "error": type(err).__name__ if err else None,
                    "reflection_called": bool(reflection_calls),
                    # G21-1 / G21-3：路由与记忆的可观测代理
                    "route_enable_tools": route_seen.get("enable_tools"),
                    "route_prompt_template": route_seen.get("prompt_template"),
                    "route_fallback_count": len(store.events_by_kinds(("route_fallback",))),
                    "tool_call_count": len(store.events_by_kinds(("tool_call",))),
                    "memory_overview": (store.latest_memory(issue["id"]) or {}).get("overview", ""),
                    # INJ-1：精确按 stage 计数，不数 verify 总数——DATE-3 已占用该 kind。
                    "external_link_advisory_count": sum(
                        1 for e in store.events_by_kinds(("verify",))
                        if _event_stage(e) == "unrelated_external_link"
                    ),
                }
        finally:
            resolve_patcher.stop()
            stop_patchers(worker)

    diffs: list[str] = []
    if "comment_contains" in expect:
        needle = expect["comment_contains"]
        if needle not in observed.get("all_text", ""):
            diffs.append(f"评论缺少「{needle}」")
    if "comment_not_contains" in expect:
        needle = expect["comment_not_contains"]
        if needle in observed.get("all_text", ""):
            diffs.append(f"评论不应包含「{needle}」")
    for key in (
        "state", "comment_count", "executor_called", "review_state_patched",
        "no_stacktrace", "delivery_comment_count", "triaged_column_present",
        "legacy_row_preserved", "reflection_called",
        "route_enable_tools", "route_prompt_template", "route_fallback_count",
        "tool_call_count", "external_link_advisory_count",
    ):
        if key in expect and observed.get(key) != expect[key]:
            diffs.append(f"{key}: 期望 {expect[key]!r}，实际 {observed.get(key)!r}")

    return {"ok": not diffs, "observed": observed, "diffs": diffs}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--draft", action="store_true", help="只打印实际行为，不判分")
    args = parser.parse_args()

    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    results = []
    for case in cases:
        result = run_case(case)
        results.append((case, result))
        if args.draft:
            print(f"[{case['id']}] {case['name']}")
            print(json.dumps(result["observed"], ensure_ascii=False, indent=2)[:800])
            print()
        elif not result["ok"]:
            print(f"FAIL {case['id']} {case['name']}")
            for d in result["diffs"]:
                print(f"  - {d}")

    if args.draft:
        return 0
    passed = sum(1 for _, r in results if r["ok"])
    total = len(results)
    print(f"{passed}/{total} passed")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
