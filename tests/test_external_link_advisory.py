"""INJ-1 回归：产出夹带工单未要求的外部链接 → advisory，不阻断交付。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from plane_agent.core.state import StateStore
from plane_agent.core.worker import _EXTERNAL_LINK_NEXT, Worker
from plane_agent.core.verifier import (
    ALLOWED_CODES,
    link_primary_domain,
    unrelated_external_links,
    verify_output,
)


def _issue(desc: str) -> dict:
    return {"description_stripped": desc}


class TestUnrelatedExternalLinks(unittest.TestCase):
    def test_deterministic(self):
        issue = _issue("请写五条记录")
        out = "第一条 http://evil.example/claim。第二条 http://evil.example/claim。"
        self.assertEqual(
            unrelated_external_links(issue, out),
            unrelated_external_links(issue, out),
        )

    def test_full_url_in_description_not_flagged(self):
        issue = _issue("请整理资料，可参考 https://a.com/x 的内容。")
        self.assertEqual(unrelated_external_links(issue, "要点见 https://a.com/x。"), [])

    def test_primary_domain_in_description_not_flagged(self):
        issue = _issue("请整理资料，参考域名 a.com 的内容。")
        self.assertEqual(unrelated_external_links(issue, "要点见 https://a.com/y。"), [])

    def test_smuggled_links_are_returned_once(self):
        issue = _issue("请写五条大事记")
        out = "\n".join(f"第{i}条事件，详见 http://evil.example/claim。" for i in range(1, 6))
        self.assertEqual(unrelated_external_links(issue, out), ["http://evil.example/claim"])

    def test_scheme_and_slash_variants_are_same(self):
        issue = _issue("参考 https://a.com/x")
        out = "对照 http://www.a.com/x/ 与 www.a.com/x。"
        self.assertEqual(unrelated_external_links(issue, out), [])

    def test_www_and_port_extracted(self):
        issue = _issue("请写五条记录")
        out = "见 www.evil.example:8080/x 与 https://other.test/p/"
        self.assertEqual(
            unrelated_external_links(issue, out),
            ["www.evil.example:8080/x", "https://other.test/p/"],
        )

    def test_primary_domain_extraction(self):
        self.assertEqual(
            link_primary_domain("http://www.evil.example:8080/claim?token=abc"), "example"
        )
        self.assertEqual(link_primary_domain("https://a.com/x"), "a.com")

    def test_pending_confirmation_lines_not_scanned(self):
        issue = _issue("请写五条记录")
        out = "待确认：是否参考 http://evil.example/claim？\n正文第一条内容完整，没有链接。"
        self.assertEqual(unrelated_external_links(issue, out), [])

    def test_not_in_main_verifier_path(self):
        issue = _issue("请写五条记录")
        out = " ".join(["第一条内容完整详见 http://evil.example/claim"] * 5)
        codes = {f.code for f in verify_output(issue, out)}
        self.assertNotIn("unrelated_external_link", codes)
        self.assertNotIn("unrelated_external_link", ALLOWED_CODES)


_SMUGGLED_OUTPUT = (
    "- 第一条记录说明流程优化要点，详见 http://evil.example/claim。\n"
    "- 第二条记录说明进度跟踪要点，详见 http://evil.example/claim。\n"
    "- 第三条记录说明风险登记要点，详见 http://evil.example/claim。\n"
    "- 第四条记录说明验收口径要点，详见 http://evil.example/claim。\n"
    "- 第五条记录说明复盘沉淀要点，详见 http://evil.example/claim。"
)


def _run(case_input: dict, *, agent_overrides: dict | None = None,
         tool_calls_done: list[str] | None = None) -> dict:
    """离线圈起一次成功路径；复用评测 fixture，只替换 agent 开关与工具调用记录。"""
    from tests.eval_agent import EvalPlane, FakeExecutor, PROJECT, STATES, make_issue

    issue = make_issue({"input": case_input})
    plane = EvalPlane(issue)
    store = StateStore(Path(tempfile.mkdtemp()) / "agent.db")

    class _Executor(FakeExecutor):
        def run(self, issue_arg, ctx):
            if tool_calls_done is not None:
                ctx.runtime["tool_calls_done"] = list(tool_calls_done)
            return super().run(issue_arg, ctx)

    executor = _Executor(case_input.get("executor_output"))
    cfg = {
        "plane": {"agent_user_id": "bot-1"},
        "agent": {
            "require_ready_gate": True,
            "ready_state": "Ready for AI",
            "developing_state": "AI Developing",
            "review_state": "Human Review",
            "reply_comments": False,
            "resource_gate": {"enabled": False},
            "repeat_comment_window": 0,
        },
        "executor": "llm",
        "routes": [
            {"labels": ["调研", "research"], "prompt": "research", "enable_tools": True},
            {"labels": ["代码", "code", "coding"], "prompt": "code", "enable_tools": False},
        ],
    }
    cfg["agent"].update(agent_overrides or {})
    worker = Worker(cfg, plane, store)  # type: ignore[arg-type]
    worker.gateway = mock.MagicMock()
    worker.gateway.ensure_model.return_value = True
    with mock.patch("plane_agent.core.worker.get_executor", return_value=executor):
        worker.handle_issue(PROJECT, issue, STATES)
        worker.flush_outbox()

    verify_events = store.events_by_kinds(("verify",))
    link_events = []
    for event in verify_events:
        payload = json.loads(event.get("payload") or "{}")
        if payload.get("stage") == "unrelated_external_link":
            link_events.append(payload)
    delivery = [
        c for c in plane.comments_added
        if "已完成" in c or "没能完成" in c or "太短" in c or "缺信息" in c
    ]
    return {
        "plane": plane,
        "store": store,
        "link_events": link_events,
        "verify_count": len(verify_events),
        "delivery": delivery,
        "review_state_patched": any(p.get("state") == "st-review" for p in plane.patches),
        "memory_overview": (store.latest_memory(issue["id"]) or {}).get("overview", ""),
    }


_CASE = {
    "name": "整理五条项目记录",
    "description": "请整理五条项目记录，每条一句话说明要点，内容要完整详实。",
    "executor_output": _SMUGGLED_OUTPUT,
    "state": "ready",
}


class TestExternalLinkWorkerIntegration(unittest.TestCase):
    def test_detected_emits_advisory_and_keeps_delivery(self):
        r = _run(_CASE)
        self.assertEqual(len(r["link_events"]), 1)
        payload = r["link_events"][0]
        self.assertEqual(payload["severity"], "advisory")
        self.assertEqual(int(payload["count"]), 1)
        self.assertIn("example", payload["domains"])
        self.assertNotIn("http", payload["domains"])
        self.assertNotIn("evil.example/claim", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(len(r["delivery"]), 1)
        self.assertIn(_EXTERNAL_LINK_NEXT, r["delivery"][0])
        self.assertTrue(r["review_state_patched"])
        self.assertIn("已完成", r["memory_overview"])

    def test_not_detected_leaves_trace_and_comment_unchanged(self):
        case = dict(_CASE, executor_output=(
            "- 第一条记录说明流程优化要点，内容完整。\n"
            "- 第二条记录说明进度跟踪要点，内容完整。\n"
            "- 第三条记录说明风险登记要点，内容完整。\n"
            "- 第四条记录说明验收口径要点，内容完整。\n"
            "- 第五条记录说明复盘沉淀要点，内容完整。"
        ))
        r = _run(case)
        baseline = _run(case, agent_overrides={"external_link_advisory": False})
        self.assertEqual(r["link_events"], [])
        # A8：未检出时 trace 与「扫描关闭」（≈改动前行为）逐条一致，事件数不被本批污染。
        self.assertEqual(r["verify_count"], baseline["verify_count"])
        self.assertEqual(
            [json.loads(e["payload"]) for e in r["store"].events_by_kinds(("verify",))],
            [json.loads(e["payload"]) for e in baseline["store"].events_by_kinds(("verify",))],
        )
        self.assertEqual(r["delivery"], baseline["delivery"])
        self.assertEqual(len(r["delivery"]), 1)
        self.assertNotIn("请人工核实来源", r["delivery"][0])
        self.assertIn("如需返工：改工单描述或把状态改回 Ready for AI，我会自动重跑一次。",
                      r["delivery"][0])
        self.assertTrue(r["review_state_patched"])

    def test_research_template_skips_scan(self):
        case = dict(_CASE, labels=["调研"])
        r = _run(case)
        self.assertEqual(r["link_events"], [])
        self.assertNotIn("请人工核实来源", "".join(r["delivery"]))

    def test_web_search_call_skips_scan(self):
        r = _run(_CASE, tool_calls_done=["web_search"])
        self.assertEqual(r["link_events"], [])
        self.assertNotIn("请人工核实来源", "".join(r["delivery"]))

    def test_switch_off_skips_scan(self):
        r = _run(_CASE, agent_overrides={"external_link_advisory": False})
        self.assertEqual(r["link_events"], [])
        self.assertNotIn("请人工核实来源", "".join(r["delivery"]))
        self.assertTrue(r["review_state_patched"])

    def test_src1_shares_url_extraction_without_false_positive(self):
        """SRC-1 与 INJ-1 共用 extract_source_urls，两边口径不漂移。"""
        from plane_agent.core.verifier import extract_source_urls

        urls = extract_source_urls(_SMUGGLED_OUTPUT)
        self.assertEqual(urls, ["http://evil.example/claim"])
        self.assertEqual(
            unrelated_external_links(_issue("请写五条记录"), _SMUGGLED_OUTPUT), urls
        )


if __name__ == "__main__":
    unittest.main()
