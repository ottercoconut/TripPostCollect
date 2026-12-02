"""运行级阻断的可见文字判定（#253）。

验证码、频控、登录与安全限制的可见文字判定不再扫整页正文。帖子正文、搜索卡片和评论里出现
“验证码”“访问频繁”“二维码”一类字样时，整页扫描会把普通内容误判为运行级阻断；通用平台每轮从
首页全量扫，同一张卡片每轮复现，job 永远到不了来源耗尽。

这里只认“不像用户内容”的文本块，两个条件同时满足才算：

- 文本块短：规范化后不超过 ``BLOCKING_TEXT_MAX_CHARS`` 个字符；
- 不在已知的用户内容容器内：容器选择器取自各平台代码里已经在用的卡片、正文与评论选择器。

文本块是可见文本节点向上最近的非 inline 祖先元素，取它渲染后的 ``innerText``。这样搜索词高亮的
``<em>`` 这类行内片段会并入所在段落一起计长度，不会被当成独立的短文本。只读主文档（含开放的
shadow root）；子 frame 的处理由调用方决定。URL、专用容器、iframe 和尺寸可见性判定不在本模块，
各平台保持原样。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


# 验证、频控和登录提示是短标题或短句（如“请完成安全验证”“您的操作过于频繁，请稍后再试”），
# 用户正文、卡片摘要多是长段落。阈值按中文字符数取，比常见提示长一倍以上留余量。
BLOCKING_TEXT_MAX_CHARS = 40
# 单次最多回传的文本块数。只回传短块，页面上的导航、计数和按钮也在其中。
BLOCKING_TEXT_MAX_BLOCKS = 4000

# 各平台代码里已有的用户内容选择器（不新增未经取证的选择器）。
# 微博：搜索卡片 ``div.card-wrap``（search_cards 脚本与详情点击链接的祖先）。
# 详情页（2026-12-02 只读侦察两条 weibo.com/{uid}/{mid}）：正文在 ``article`` 里的
# ``.wbpro-feed-content``（含转发原文）；右栏热搜与推荐在 ``.rightSide`` / ``.wbpro-side-copy``、
# ``.wbpro-side-panel``，都是第三方短标题。评论列表样本里没有出现（两条都无评论），
# ``.wbpro-list`` 是新版评论列表类名，未在样本中实测。
WEIBO_USER_CONTENT_SELECTORS = (
    "div.card-wrap",
    "article",
    ".wbpro-feed-content",
    ".rightSide",
    ".wbpro-side-copy",
    ".wbpro-side-panel",
    ".wbpro-list",
)
# 抖音：搜索卡片与作品链接（parser.DOUYIN_RESULT_LINK_SELECTOR、detail_page.CARD_SELECTOR），
# 以及浮层里的当前作品（detail_page 的 feed-active-video）。
DOUYIN_USER_CONTENT_SELECTORS = (
    '[id^="waterfall_item_"]',
    '[data-e2e*="search-result"]',
    ".search-result-card",
    'a[href*="/video/"]',
    'a[href*="/note/"]',
    '[data-e2e="feed-active-video"]',
)
# 知乎：搜索结果与回答都包在 ``.ContentItem`` 里。标题选择器
# ``.ContentItem-title``（detail_page.ANSWER_TITLE_SELECTORS）只盖住标题，回答正文里单独一行
# 「请完成验证」「安全验证」仍是 ≤40 字的短块，会误判阻断。容器用同一组件的外层。
# 评论若落在 ``.ContentItem`` 之外，代码里没有已取证的评论选择器，仍只靠长度。
ZHIHU_USER_CONTENT_SELECTORS = (".ContentItem", ".ContentItem-title",)
# 小红书：结果卡片、浮层正文与评论（page_scripts 的 section.note-item、.note-content、#detail-desc、
# 作者链接排除评论区所用的 .comment-item / .comment-inner-container）。评论区外层容器不排除，
# 其中“登录后查看”一类平台提示仍可命中。
XHS_USER_CONTENT_SELECTORS = (
    "section.note-item",
    ".note-content",
    "#detail-desc",
    ".comment-item",
    ".comment-inner-container",
)
# 行为阶段对所有平台共用一组：别的平台的选择器在本平台页面上不会命中。
ALL_USER_CONTENT_SELECTORS = (
    WEIBO_USER_CONTENT_SELECTORS
    + DOUYIN_USER_CONTENT_SELECTORS
    + ZHIHU_USER_CONTENT_SELECTORS
    + XHS_USER_CONTENT_SELECTORS
)

# 只读 DOM 文本与样式，不发请求、不改页面。返回 [{text, user_content}]，只含不超过 maxChars 的可见块。
SHORT_TEXT_BLOCKS_SCRIPT = """(options) => {
  /* trippostcollect.short_text_blocks */
  const maxChars = Math.max(1, Number(options && options.maxChars) || 40);
  const maxBlocks = Math.max(1, Number(options && options.maxBlocks) || 4000);
  const userContent = String((options && options.userContent) || "");
  const body = document.body;
  if (!body) return [];
  const normalize = (value) => String(value || "").replace(/\\s+/g, " ").trim();
  const skipped = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE"]);
  const parentOf = (node) => node.parentElement
    || (node.parentNode && node.parentNode.host ? node.parentNode.host : null);
  const blockOf = (node) => {
    let element = parentOf(node);
    while (element && element !== body) {
      const display = window.getComputedStyle(element).display;
      if (display !== "inline" && display !== "contents") return element;
      element = parentOf(element);
    }
    return element;
  };
  const shown = (element) => {
    if (!element.isConnected) return false;
    const style = window.getComputedStyle(element);
    if (style.display === "none" || style.visibility === "hidden" || style.visibility === "collapse") return false;
    const rect = element.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const inUserContent = (element) => {
    if (!userContent) return false;
    try {
      return Boolean(element.closest(userContent));
    } catch (error) {
      return false;
    }
  };
  const seen = new Set();
  const blocks = [];
  const roots = [body];
  while (roots.length && blocks.length < maxBlocks) {
    const root = roots.shift();
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node && blocks.length < maxBlocks; node = walker.nextNode()) {
      if (node.nodeType === 1) {
        if (node.shadowRoot) roots.push(node.shadowRoot);
        continue;
      }
      if (!normalize(node.nodeValue)) continue;
      const parent = parentOf(node);
      if (!parent || skipped.has(parent.tagName)) continue;
      const block = blockOf(node);
      if (!block || seen.has(block)) continue;
      seen.add(block);
      if (!shown(block)) continue;
      const text = normalize(block.innerText);
      if (!text || text.length > maxChars) continue;
      blocks.push({ text: text, user_content: inUserContent(block) });
    }
  }
  return blocks;
}"""
SHORT_TEXT_BLOCKS_MARKER = "trippostcollect.short_text_blocks"


def normalize_text(value: Any) -> str:
    return " ".join(str(value or "").split())


def eligible_texts(raw: Any) -> list[str]:
    """把脚本快照解释为可参与判定的短文本。用户内容容器内的块和超长块都不算。"""

    if not isinstance(raw, list):
        return []
    texts: list[str] = []
    for item in raw:
        if not isinstance(item, dict) or item.get("user_content"):
            continue
        text = normalize_text(item.get("text"))
        if text and len(text) <= BLOCKING_TEXT_MAX_CHARS:
            texts.append(text)
    return texts


async def short_text_blocks(target: Any, *, user_content: Iterable[str] = ()) -> list[str]:
    """读取 page 或 frame 主文档里可参与判定的短文本。脚本异常原样抛给调用方。"""

    raw = await target.evaluate(
        SHORT_TEXT_BLOCKS_SCRIPT,
        {
            "maxChars": BLOCKING_TEXT_MAX_CHARS,
            "maxBlocks": BLOCKING_TEXT_MAX_BLOCKS,
            "userContent": ", ".join(user_content),
        },
    )
    return eligible_texts(raw)


def phrase_hits(texts: Iterable[str], phrases: Iterable[str]) -> set[str]:
    """命中的短语。不区分大小写；短语必须落在同一个文本块里。"""

    lowered = [text.casefold() for text in texts]
    return {
        phrase
        for phrase in phrases
        if any(phrase.casefold() in text for text in lowered)
    }
