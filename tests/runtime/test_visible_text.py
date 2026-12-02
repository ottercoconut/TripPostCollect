"""#253 运行级阻断的可见文字只认用户内容之外的短文本块。

脚本经 Playwright 自带的 node 在最小假 DOM 上执行，不启动浏览器、不访问网络。
"""

from __future__ import annotations

import json
import subprocess

import pytest
from playwright._impl._driver import compute_driver_executable

from trippostcollect.runtime import visible_text
from trippostcollect.runtime.visible_text import (
    BLOCKING_TEXT_MAX_CHARS,
    SHORT_TEXT_BLOCKS_MARKER,
    SHORT_TEXT_BLOCKS_SCRIPT,
    eligible_texts,
    phrase_hits,
    short_text_blocks,
)


# 假 DOM：节点规格 {tag, display, visibility, size, matches, children, shadow}；字符串子节点是文本节点。
# innerText 只拼可见后代（display none / visibility hidden 不计），非 inline 子块之间换行。
NODE_RUNNER = r"""
const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
function build(spec, parent) {
  if (typeof spec === "string") {
    return { nodeType: 3, nodeValue: spec, parentElement: parent && parent.nodeType === 1 ? parent : null,
             parentNode: parent };
  }
  const el = {
    nodeType: 1,
    tagName: (spec.tag || "div").toUpperCase(),
    isConnected: true,
    style: { display: spec.display || "block", visibility: spec.visibility || "visible" },
    size: spec.size || [100, 20],
    matches: spec.matches || [],
    parentElement: parent && parent.nodeType === 1 ? parent : null,
    parentNode: parent,
    childNodes: [],
    shadowRoot: null,
  };
  el.childNodes = (spec.children || []).map((child) => build(child, el));
  if (spec.shadow) {
    const root = { nodeType: 11, host: el, childNodes: [] };
    root.childNodes = spec.shadow.map((child) => build(child, root));
    el.shadowRoot = root;
  }
  el.getBoundingClientRect = () => ({ width: el.size[0], height: el.size[1] });
  el.closest = (selector) => {
    const wanted = selector.split(",").map((item) => item.trim());
    for (let node = el; node; node = node.parentElement) {
      if (node.matches.some((name) => wanted.includes(name))) return node;
    }
    return null;
  };
  Object.defineProperty(el, "innerText", { get: () => textOf(el) });
  return el;
}
function hidden(el) {
  return el.style.display === "none" || el.style.visibility === "hidden";
}
function textOf(el) {
  const parts = [];
  for (const child of el.childNodes) {
    if (child.nodeType === 3) parts.push(child.nodeValue);
    else if (!hidden(child)) parts.push(child.style.display === "inline" ? textOf(child) : "\n" + textOf(child) + "\n");
  }
  if (el.shadowRoot) for (const child of el.shadowRoot.childNodes) {
    if (child.nodeType === 3) parts.push(child.nodeValue);
    else if (!hidden(child)) parts.push("\n" + textOf(child) + "\n");
  }
  return parts.join("");
}
function descendants(root) {
  const out = [];
  const visit = (node) => {
    for (const child of node.childNodes || []) {
      out.push(child);
      if (child.nodeType === 1) visit(child);
    }
  };
  visit(root);
  return out;
}
const body = build({ tag: "body", size: [1200, 800], children: input.body }, null);
global.NodeFilter = { SHOW_ELEMENT: 1, SHOW_TEXT: 4 };
global.window = { getComputedStyle: (el) => el.style };
global.document = {
  body,
  createTreeWalker: (root) => {
    const nodes = descendants(root);
    let index = -1;
    return { nextNode: () => { index += 1; return index < nodes.length ? nodes[index] : null; } };
  },
};
const result = eval("(" + input.script + ")")(input.options);
process.stdout.write(JSON.stringify(result));
"""


def run_script(body: list, *, user_content: str = "div.card-wrap") -> list[dict]:
    node, _cli = compute_driver_executable()
    payload = {
        "script": SHORT_TEXT_BLOCKS_SCRIPT,
        "options": {"maxChars": BLOCKING_TEXT_MAX_CHARS, "maxBlocks": 4000, "userContent": user_content},
        "body": body,
    }
    completed = subprocess.run(
        [str(node), "-e", NODE_RUNNER],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
        env={},
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_zhihu_content_item_short_paragraph_is_user_content():
    # 回答正文的短段落在 .ContentItem 内，不在 .ContentItem-title 里。
    blocks = run_script(
        [
            {
                "matches": [".ContentItem"],
                "children": [
                    {"tag": "h2", "matches": [".ContentItem-title"], "children": ["标题"]},
                    {"tag": "p", "children": ["需要验证码"]},
                    {"tag": "p", "children": ["请完成验证"]},
                ],
            },
            {"children": ["请完成安全验证"]},
        ],
        user_content=".ContentItem, .ContentItem-title",
    )

    marked = {item["text"]: item["user_content"] for item in blocks}
    assert marked["需要验证码"] is True
    assert marked["请完成验证"] is True
    assert marked["标题"] is True
    assert eligible_texts(blocks) == ["请完成安全验证"]


def test_script_keeps_short_prompts_and_marks_cards():
    blocks = run_script([
        {"matches": ["div.card-wrap"], "children": [{"tag": "p", "children": ["不要透露验证码"]}]},
        {"children": [{"children": ["请完成安全验证"]}, {"children": ["拖动滑块完成拼图"]}]},
    ])

    assert {"text": "不要透露验证码", "user_content": True} in blocks
    assert {"text": "请完成安全验证", "user_content": False} in blocks
    assert {"text": "拖动滑块完成拼图", "user_content": False} in blocks
    assert eligible_texts(blocks) == ["请完成安全验证", "拖动滑块完成拼图"]


def test_inline_highlight_is_measured_with_its_paragraph():
    # 搜索高亮的 <em> 是 inline，并入所在段落计长度；长段落整体不算。
    head = "周末去青岛栈桥，排队的人很多。景区一直广播提醒：任何人向你索要短信"
    tail = "都是诈骗，陌生链接不要点。"
    blocks = run_script([
        {"tag": "p", "children": [head, {"tag": "em", "display": "inline", "children": ["验证码"]}, tail]},
    ])

    assert len(head + "验证码" + tail) > BLOCKING_TEXT_MAX_CHARS
    assert blocks == []


def test_hidden_empty_and_script_text_are_skipped():
    blocks = run_script([
        {"display": "none", "children": ["访问频繁"]},
        {"visibility": "hidden", "children": ["操作过于频繁"]},
        {"size": [0, 0], "children": ["验证码"]},
        {"tag": "script", "children": ["var tip = '验证码';"]},
        {"children": ["   "]},
    ])

    assert blocks == []


def test_open_shadow_root_text_is_read():
    blocks = run_script([
        {"tag": "x-verify", "display": "inline", "shadow": [{"children": ["请完成安全验证"]}]},
    ])

    assert eligible_texts(blocks) == ["请完成安全验证"]


def test_text_directly_in_a_short_body_counts():
    # 纯文字的频控页可能把提示直接放在 body 下。
    assert eligible_texts(run_script(["访问频繁，请稍后再试"])) == ["访问频繁，请稍后再试"]


def test_without_user_content_selectors_nothing_is_marked():
    blocks = run_script(
        [{"matches": ["div.card-wrap"], "children": ["不要透露验证码"]}],
        user_content="",
    )

    assert blocks == [{"text": "不要透露验证码", "user_content": False}]


def test_eligible_texts_rechecks_length_and_user_content():
    raw = [
        {"text": "  请完成\n安全验证 ", "user_content": False},
        {"text": "不要透露验证码", "user_content": True},
        {"text": "验" * (BLOCKING_TEXT_MAX_CHARS + 1), "user_content": False},
        {"text": "", "user_content": False},
        "not-a-block",
    ]

    assert eligible_texts(raw) == ["请完成 安全验证"]
    assert eligible_texts({"hits": ["验证码"]}) == []
    assert eligible_texts(None) == []


def test_phrase_hits_need_the_phrase_inside_one_block():
    texts = ["访问", "频繁", "Requests Too Frequent"]

    assert phrase_hits(texts, ("访问频繁",)) == set()
    assert phrase_hits(texts, ("requests too frequent",)) == {"requests too frequent"}


@pytest.mark.asyncio
async def test_short_text_blocks_passes_limits_and_selectors():
    calls = []

    class Page:
        async def evaluate(self, script, arg=None):
            calls.append((script, arg))
            return [{"text": "请完成安全验证", "user_content": False}]

    assert await short_text_blocks(Page(), user_content=("div.card-wrap", ".comment-item")) == ["请完成安全验证"]
    script, arg = calls[0]
    assert SHORT_TEXT_BLOCKS_MARKER in script
    assert arg == {
        "maxChars": BLOCKING_TEXT_MAX_CHARS,
        "maxBlocks": visible_text.BLOCKING_TEXT_MAX_BLOCKS,
        "userContent": "div.card-wrap, .comment-item",
    }


def test_user_content_selectors_are_plain_css():
    # Playwright 专有的 :visible 等伪类在 closest() 里会抛错，整组选择器就失效。
    for selector in visible_text.ALL_USER_CONTENT_SELECTORS:
        assert ":visible" not in selector and "text=" not in selector and "xpath=" not in selector


def test_weibo_detail_body_and_side_titles_are_user_content() -> None:
    """#253：微博详情正文（article / .wbpro-feed-content）与右栏热搜标题里的短句不参与阻断判定。"""
    from trippostcollect.runtime.visible_text import WEIBO_USER_CONTENT_SELECTORS

    user_content = ", ".join(WEIBO_USER_CONTENT_SELECTORS)
    body = [
        {"tag": "article", "matches": ["article"], "children": [
            {"tag": "div", "matches": [".wbpro-feed-content"], "children": ["不要透露验证码"]},
        ]},
        {"tag": "div", "matches": [".rightSide", ".wbpro-side-copy"], "children": ["警方：请稍后再试别转账"]},
        {"tag": "div", "children": ["请输入验证码"]},
    ]
    blocks = run_script(body, user_content=user_content)
    assert eligible_texts(blocks) == ["请输入验证码"]
