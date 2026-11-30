"""实测本地模型的 function calling / 工具调用能力。

场景：
  A. 需要联网的事实题 —— 期望模型主动输出 tool_calls(web_search)
  B. 不需要联网的知识题 —— 期望模型直接作答，不误调工具
  C. 给定 tool 结果后 —— 期望模型基于结果给出答案，不自己编

用法：python bench_toolcall.py [model_id]
"""
import json
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:1234/v1"
MODEL = sys.argv[1] if len(sys.argv) > 1 else "qwen2.5-coder-7b-instruct"

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the internet for up-to-date information. Use this when the question needs real-time or factual data you cannot know from training.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "the search query"}
                },
                "required": ["query"],
            },
        },
    }
]


def call(messages, with_tools=True):
    payload = {
        "model": MODEL,
        "messages": messages,
        "max_tokens": 600,
        "temperature": 0.2,
    }
    # qwen3 系列是混合思考模型，必须关思考，否则 content 空
    payload["enable_thinking"] = False
    if with_tools:
        payload["tools"] = TOOLS
        payload["tool_choice"] = "auto"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        BASE + "/chat/completions",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=300) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return body, time.time() - t0


def summarize(tag, body, elapsed):
    msg = body["choices"][0]["message"]
    tc = msg.get("tool_calls") or []
    content = (msg.get("content") or "").strip()
    finish = body["choices"][0].get("finish_reason")
    usage = body.get("usage", {})
    print(f"\n=== {tag} ===")
    print(f"耗时 {elapsed:.1f}s | finish={finish} | tokens={usage.get('completion_tokens')} | 工具调用数={len(tc)}")
    if tc:
        for t in tc:
            fn = t.get("function", {})
            print(f"  tool_call: {fn.get('name')}({fn.get('arguments')})")
    print(f"  content[:200]: {content[:200]!r}")


# A. 需要联网的事实题
a, ta = call([
    {"role": "system", "content": "You are a helpful assistant. Use web_search when you need real-time or factual information you cannot be sure about."},
    {"role": "user", "content": "2026 年某全国性考试的报名人数是多少？请给出确切结论。"},
])
summarize("A 事实题（期望主动 web_search）", a, ta)

# B. 不需要联网的知识题
b, tb = call([
    {"role": "system", "content": "You are a helpful assistant. Use web_search when you need real-time or factual information you cannot be sure about."},
    {"role": "user", "content": "用一句话解释什么是快速排序。"},
])
summarize("B 知识题（期望直接答、不误调）", b, tb)

# C. 给定 tool 结果后能否正常作答
c, tc_ = call([
    {"role": "system", "content": "You are a helpful assistant."},
    {"role": "user", "content": "2026 年某全国性考试的报名人数是多少？"},
    {"role": "assistant", "content": None, "tool_calls": [{
        "id": "call_1", "type": "function",
        "function": {"name": "web_search", "arguments": '{"query":"2026 全国考试 报名人数"}'},
    }]},
    {"role": "tool", "tool_call_id": "call_1", "content": "查询无结果：未找到该考试的公开报名人数信息。"},
])
summarize("C 给定结果后作答（期望不编造）", c, tc_)

print("\n完成。")
