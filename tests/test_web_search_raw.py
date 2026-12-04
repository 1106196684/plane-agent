"""V2-B1：搜索正文（raw_content）选段 + 来源清单防污染。

覆盖三件事：
1. 打开 include_raw_content 后，正文按查询相关性选段，而不是只给 500 字摘要；
2. 正文里的无关外链不进「来源清单」，result_sources 只读清单；
3. include_raw_content=false 时退回旧行为（只剩摘要），保证可回滚。
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

from plane_agent.tools import web_search


def _resp(payload: dict):
    """构造一个 urlopen 上下文管理器替身。"""
    r = mock.MagicMock()
    r.__enter__ = mock.Mock(return_value=r)
    r.__exit__ = mock.Mock(return_value=False)
    r.read.return_value = json.dumps(payload).encode()
    return r


class TestRawContentSelection(unittest.TestCase):
    def _cfg(self, **ws):
        cfg = {"web_search": {"api_key": "k", "result_chars": 500, "max_chars": 4000}}
        cfg["web_search"].update(ws)
        return cfg

    def test_raw_content_used_and_relevant_paragraph_picked(self):
        """正文里与查询最相关的段落必须被选中，哪怕它排在很后面。"""
        noise = "\n\n".join(f"无关段落{i}，讲的是天气和交通。" for i in range(30))
        relevant = "Qwen4 落地手册的第三章给出部署步骤与参数说明。"
        payload = {"results": [{
            "title": "手册",
            "url": "https://example.com/manual",
            "content": "摘要一句话",           # 摘要很短
            "raw_content": noise + "\n\n" + relevant,
        }]}
        with mock.patch.object(web_search, "_request", return_value=payload):
            text = web_search.web_search("Qwen4 部署步骤", self._cfg())
        self.assertIn("正文节选", text)
        self.assertIn("部署步骤", text)        # 相关段落被选中
        self.assertIn("来源清单", text)
        self.assertIn("https://example.com/manual", text)

    def test_body_urls_do_not_enter_source_manifest(self):
        """正文里出现的无关链接不得出现在来源清单（避免污染证据链）。"""
        payload = {"results": [{
            "title": "T",
            "url": "https://top.example/a",
            "content": "摘要",
            "raw_content": "正文里提到 https://ad.example/spam 这个广告站。",
        }]}
        with mock.patch.object(web_search, "_request", return_value=payload):
            text = web_search.web_search("q", self._cfg())
        sources = web_search.result_sources(text)
        self.assertEqual(sources, ["https://top.example/a"])
        self.assertNotIn("ad.example", sources)

    def test_result_sources_reads_only_manifest(self):
        text = (
            "搜索「x」的结果：\n1. T\n   来源：https://a.example\n   正文节选：见 https://b.example\n\n"
            + web_search.SOURCE_MANIFEST_HEADER
            + "\n- https://a.example"
        )
        self.assertEqual(web_search.result_sources(text), ["https://a.example"])

    def test_result_sources_empty_on_legacy_text(self):
        self.assertEqual(web_search.result_sources("搜索「x」的结果：\n1. T\n   来源：https://a"), [])

    def test_raw_content_off_falls_back_to_snippet(self):
        """显式关掉开关时退回旧行为：只有摘要，不出现「正文节选」。"""
        payload = {"results": [{
            "title": "T", "url": "https://a.example",
            "content": "这是摘要", "raw_content": "这是很长的正文" * 50,
        }]}
        with mock.patch.object(web_search, "_request", return_value=payload):
            text = web_search.web_search("q", self._cfg(include_raw_content=False))
        self.assertIn("摘要：", text)
        self.assertNotIn("正文节选", text)
        self.assertIn("来源清单", text)  # 来源清单与正文开关无关，始终给出

    def test_budget_respected(self):
        """选段后正文仍受 per-result 预算约束，不得撑爆小模型上下文。"""
        payload = {"results": [{
            "title": "T", "url": "https://a.example", "content": "摘要",
            "raw_content": "段落内容很长" * 200,
        }]}
        with mock.patch.object(web_search, "_request", return_value=payload):
            text = web_search.web_search("q", self._cfg(max_chars=400, result_chars=300))
        # 正文主体被裁到 result_chars，clip 标记「…」必须出现；整体不失控
        self.assertIn("…", text)
        self.assertLess(len(text), 600)

    def test_long_urls_keep_manifest_without_body_pollution(self):
        """清单超长时只截断条目数，不删除整段清单。

        旧实现在清单超过 max_chars 一半时清空 manifest，llm 侧回退全文抽取，
        正文节选里的无关外链会混入 source_urls，绕过 B1 来源隔离。
        """
        payload = {"results": [
            {
                "title": f"T{i}",
                "url": "https://example.com/" + ("x" * 220) + str(i),
                "content": "摘要",
                "raw_content": "正文提到 https://ad.example/spam 广告站。",
            }
            for i in range(5)
        ]}
        with mock.patch.object(web_search, "_request", return_value=payload):
            text = web_search.web_search("q", self._cfg(max_chars=2000))
        sources = web_search.result_sources(text)
        self.assertTrue(sources, "长 URL 场景仍必须有来源清单")
        self.assertGreaterEqual(len(sources), 1)
        self.assertTrue(all(u.startswith("https://example.com/") for u in sources))
        self.assertFalse(any("ad.example" in u for u in sources))
        self.assertLessEqual(len(text), 2000)
        self.assertIn("来源因预算省略", text)

    def test_single_oversized_url_kept_whole(self):
        """单条 URL 就超预算时保留完整 URL，不产出失效的截断链接。"""
        long_url = "https://example.com/" + "y" * 1900
        payload = {"results": [{"title": "T", "url": long_url, "content": "摘要"}]}
        with mock.patch.object(web_search, "_request", return_value=payload):
            text = web_search.web_search("q", self._cfg(max_chars=2000))
        self.assertEqual(web_search.result_sources(text), [long_url])

    def test_total_output_never_exceeds_max_chars(self):
        """V2-B1：来源清单也计入预算，输出总量严格不超 max_chars。"""
        payload = {"results": [
            {
                "title": f"T{i}",
                "url": f"https://example.com/page-{i}",
                "content": "摘要",
                "raw_content": "正文内容很长" * 300,
            }
            for i in range(5)
        ]}
        with mock.patch.object(web_search, "_request", return_value=payload):
            text = web_search.web_search("q", self._cfg(max_chars=800, result_chars=200))
        self.assertLessEqual(len(text), 800)
        self.assertIn("来源清单", text)


if __name__ == "__main__":
    unittest.main()
