"""SM-5：领取前能力边界检查——识别工单要求但 worker 不具备的外部动作。

worker 工具集只有 web_search / read_issue / set_state / add_comment，
没有下载文件、上传附件、写本地文件、抓取网页保存等外部动作能力。
若工单明确要求这类动作却照常领取，会走进 too_short 死路或陈述式弃答假完成。

设计原则（advisory 性质、不误拦）：
- 只匹配「动词 + 外部动作宾语」的显式组合，不做语义推断；
- 只读查询（查一下/搜索/看看/了解）不拦——web_search 能做；
- "贴到评论"这类可用纯文本复述满足的不拦，只有"贴附件/上传文件"才拦；
- 否定式的外部动作（"不要下载文件""不作为附件交付"）是排除交付形态，
  不是要求执行该动作，不能当成能力缺口；同一句里后面的肯定要求仍要拦；
- 纯函数：不调 Plane / LLM / 时钟，不抛异常。
"""
from __future__ import annotations

import re

# 明确的外部动作要求模式：命中任一即视为超出工具集。
# 每组都是「动作动词 + 外部载体」，避免单独"下载"两字误拦（如"下载量增长"）。
_OUT_OF_SCOPE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(下载|抓取|爬取|拉取).{0,12}(文件|手册|文档|附件|安装包|资料包|报表文件)"),
    re.compile(r"(上传|附加|添加).{0,8}(附件|文件|图片|截图|文档)"),
    re.compile(r"(贴|放|传).{0,6}(到|进|至).{0,4}(附件|网盘|云盘)"),
    re.compile(r"(写入|保存到|存到|创建).{0,8}(本地文件|磁盘|目录|路径|文件里)"),
    re.compile(r"(联网|在线).{0,6}(下载|抓取|爬取|保存文件)"),
    # 明确要求把内容作为附件交付（而非贴在评论正文）
    re.compile(r"(作为|以).{0,4}附件.{0,6}(交付|提交|发送|给出)"),
)


# 否定前缀：紧贴动作之前，允许「把/将/直接」等垫字与冒号/空白。
# 「不得不下载」是肯定要求，用 (?<!得) 排除，避免反向误放行。
_NEGATION_BEFORE = re.compile(
    r"(?:不需要|不要求|无需|不用|不必|不能|禁止|请勿|不得(?!不)|不要|别|勿|(?<!得)不(?!得))"
    r"(?:[：:\s]|[把将][^，,。；;\n]{0,6}|直接|再|也|就|去|给)*$"
)


def _is_negated(text: str, start: int) -> bool:
    """判断 start 处的动作是否处于紧邻的否定语境（只看前 12 字）。"""
    prefix = text[max(0, start - 12):start]
    return bool(_NEGATION_BEFORE.search(prefix))


def capability_gap(description: str) -> str:
    """返回工单要求的第一个超出工具集的外部动作描述；无则返回空串。

    逐个模式找全部命中，跳过被否定的那一处；所以「不要下载文件，
    改成上传附件」仍会因「上传附件」被拦，而纯否定描述不拦。
    """
    text = (description or "").strip()
    if not text:
        return ""
    for pat in _OUT_OF_SCOPE_PATTERNS:
        for m in pat.finditer(text):
            if not _is_negated(text, m.start()):
                return m.group(0)
    return ""


def issue_capability_gap(issue: dict) -> str:
    """从工单取描述（兼容 stripped / html / description），返回能力缺口。"""
    desc = (issue.get("description_stripped") or "").strip()
    if not desc:
        html = issue.get("description_html") or ""
        if html:
            desc = re.sub(r"<[^>]+>", " ", html)
    if not desc:
        desc = (issue.get("description") or "").strip()
    return capability_gap(desc)
