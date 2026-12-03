"""#211 微博桌面搜索：假页面、假 locator、假账本。不访问平台、不启动浏览器、不写真实库。"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from dataclasses import replace

import pytest
from playwright._impl._driver import compute_driver_executable

from trippostcollect.application.collection import load_pagination_evidence
from support.weibo_adapter import crawler as make_crawler
from support.weibo_adapter import settings
from trippostcollect.platforms.weibo import detail_page as detail_mod
from trippostcollect.platforms.weibo.detail_page import WeiboDetailPages
from trippostcollect.platforms.weibo.page_scripts import DOM_SCRIPTS, STATE_SCRIPTS
from trippostcollect.platforms.weibo.search_page import (
    FILTER_SIGNATURE,
    HOME_URL,
    WeiboPageCapture,
    WeiboSearchPageInvalid,
    blocking_code_for_page,
    classify_search_page,
    search_url,
)
from trippostcollect.runtime.visible_text import SHORT_TEXT_BLOCKS_MARKER


NEXT = "div.m-page2 a.next"
NODE_RUNNER = r"""
const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
function element(attrs, text, queries) {
  const className = attrs.class || "";
  return {
    getAttribute: (key) => (Object.prototype.hasOwnProperty.call(attrs, key) ? attrs[key] : null),
    hasAttribute: (key) => Object.prototype.hasOwnProperty.call(attrs, key),
    className,
    classList: { contains: (name) => className.split(/\s+/).includes(name) },
    textContent: text,
    querySelector: (sel) => queries[sel] || null,
    querySelectorAll: (sel) => queries[sel] || [],
  };
}
const uidResults = input.uidCases.map((item) => {
  global.window = { $CONFIG: item.config };
  const value = eval("(" + input.uid + ")")();
  return { value, leaked: JSON.stringify(value).includes("secret-uid") };
});
const ua = (function () {
  const navigator = { userAgent: "SyntheticAgent/1" };
  return eval("(" + input.ua + ")")();
})();
const link = element({ href: "//weibo.com/88/Abc12?refer=1" }, "", {});
const card = element(
  { mid: "525", class: "card-wrap", "action-type": "feed_list_item" },
  "",
  { "div.from a": [link] },
);
const cur = element({}, "2", {});
const info = element({}, input.pageInfo == null ? "共50页/500条" : input.pageInfo, {});
const next = element({ class: "next disabled", href: "/x" }, "下一页", {});
const pageLink = element({}, input.pageLink == null ? "50" : input.pageLink, {});
const pager = element({ class: "m-page2" }, "", {
  "li.cur": cur,
  "span.page-info": info,
  "a.next": next,
  "a, li": [cur, next, pageLink],
});
global.document = {
  querySelectorAll: (sel) => (
    sel === 'div.card-wrap[action-type="feed_list_item"][mid]' ? [card] : []
  ),
  querySelector: (sel) => (sel === "div.m-page2" ? pager : null),
  body: { innerText: input.bodyText || "其他文字找到0条结果" },
  scrollingElement: { scrollTop: 10, clientHeight: 20, scrollHeight: 100 },
};
const search = eval("(" + input.cards + ")")();
const bottom = eval("(" + input.bottom + ")")();
process.stdout.write(JSON.stringify({ uidResults, ua, search, bottom }));
"""


def run_scripts(body_text: str = "", **extra) -> dict:
    node, _cli = compute_driver_executable()
    payload = {
        "bodyText": body_text,
        "uid": STATE_SCRIPTS["weibo.config_uid"],
        "ua": STATE_SCRIPTS["weibo.user_agent"],
        "cards": DOM_SCRIPTS["weibo.search_cards"],
        "bottom": DOM_SCRIPTS["weibo.at_bottom"],
        "uidCases": [
            {"config": {"uid": "secret-uid"}},
            {"config": {"uid": 0}},
            {"config": {"uid": ""}},
            {"config": {"uid": "0"}},
            {"config": {}},
        ],
        **extra,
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


# 假 DOM 上执行已登记的搜索卡片脚本。不启动浏览器、不访问网络。
CARD_NODE_RUNNER = r"""
const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
function build(spec, parent) {
  const el = {
    nodeType: 1,
    tagName: String(spec.tag || "div").toUpperCase(),
    className: spec.class || "",
    attrs: spec.attrs || {},
    parentElement: parent,
    children: [],
    textContent: spec.text || "",
  };
  el.getAttribute = (key) => (
    Object.prototype.hasOwnProperty.call(el.attrs, key) ? el.attrs[key] : null
  );
  el.hasAttribute = (key) => Object.prototype.hasOwnProperty.call(el.attrs, key);
  el.children = (spec.children || []).map((child) => build(child, el));
  const queryAllFn = (sel) => queryAll(el, sel);
  el.querySelector = (sel) => queryAllFn(sel)[0] || null;
  el.querySelectorAll = (sel) => queryAllFn(sel);
  if (spec.throwQuery) {
    el.querySelector = () => { throw new Error("probe"); };
    el.querySelectorAll = (sel) => {
      if (sel === "div.from a") return queryAllFn(sel);
      throw new Error("probe");
    };
  }
  return el;
}
function descendants(root) {
  const out = [];
  const visit = (node) => {
    for (const child of node.children || []) {
      out.push(child);
      visit(child);
    }
  };
  visit(root);
  return out;
}
function splitGroups(selector) {
  const groups = [];
  let current = "";
  let quote = "";
  for (const ch of selector) {
    if (quote) {
      current += ch;
      if (ch === quote) quote = "";
      continue;
    }
    if (ch === "\"" || ch === "'") {
      quote = ch;
      current += ch;
      continue;
    }
    if (ch === ",") {
      if (current.trim()) groups.push(current.trim());
      current = "";
      continue;
    }
    current += ch;
  }
  if (current.trim()) groups.push(current.trim());
  return groups;
}
function parseCompound(source) {
  const spec = { tag: "", classes: [], attrs: [] };
  const text = source.trim();
  let index = 0;
  if (/^[A-Za-z]/.test(text)) {
    const tag = /^[A-Za-z][\w-]*/.exec(text);
    spec.tag = tag[0].toUpperCase();
    index = tag[0].length;
  }
  while (index < text.length) {
    if (text[index] === ".") {
      const found = /^\.([_A-Za-z][\w-]*)/.exec(text.slice(index));
      if (!found) return null;
      spec.classes.push(found[1]);
      index += found[0].length;
      continue;
    }
    if (text[index] === "[") {
      const found = /^\[([^\]=~\s]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\]]+)))?\]/.exec(text.slice(index));
      if (!found) return null;
      const value = found[2] != null ? found[2] : found[3] != null ? found[3] : found[4];
      spec.attrs.push({
        name: found[1],
        value: value == null ? null : value,
        present: value == null,
      });
      index += found[0].length;
      continue;
    }
    return null;
  }
  return spec;
}
function matches(el, spec) {
  if (spec.tag && el.tagName !== spec.tag) return false;
  const classes = String(el.className || "").split(/\s+/).filter(Boolean);
  if (!spec.classes.every((name) => classes.includes(name))) return false;
  for (const attr of spec.attrs) {
    if (!Object.prototype.hasOwnProperty.call(el.attrs, attr.name)) return false;
    if (!attr.present && String(el.attrs[attr.name]) !== String(attr.value)) return false;
  }
  return true;
}
function queryAll(root, selector) {
  const found = [];
  const seen = new Set();
  for (const group of splitGroups(selector)) {
    const compounds = group.split(/\s+/).filter(Boolean).map(parseCompound);
    if (compounds.some((item) => item == null)) continue;
    const walk = (nodes, depth) => {
      for (const node of nodes) {
        if (!matches(node, compounds[depth])) continue;
        if (depth === compounds.length - 1) {
          if (!seen.has(node)) {
            seen.add(node);
            found.push(node);
          }
        } else {
          walk(descendants(node), depth + 1);
        }
      }
    };
    walk(descendants(root), 0);
  }
  return found;
}
const body = build({ tag: "body", children: input.cards || [] }, null);
body.innerText = "";
global.document = {
  body,
  querySelectorAll: (sel) => queryAll(body, sel),
  querySelector: (sel) => queryAll(body, sel)[0] || null,
};
const search = eval("(" + input.script + ")")();
process.stdout.write(JSON.stringify(search));
"""


def run_card_dom(cards: list) -> dict:
    node, _cli = compute_driver_executable()
    completed = subprocess.run(
        [str(node), "-e", CARD_NODE_RUNNER],
        input=json.dumps({"script": DOM_SCRIPTS["weibo.search_cards"], "cards": cards}),
        capture_output=True,
        text=True,
        timeout=60,
        env={},
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def dom_node(tag="div", class_name="", attrs=None, children=None, *, throw_query=False):
    spec: dict = {"tag": tag, "children": list(children or [])}
    if class_name:
        spec["class"] = class_name
    if attrs:
        spec["attrs"] = attrs
    if throw_query:
        spec["throwQuery"] = True
    return spec


def feed_card(mid: str, children: list, *, throw_query=False) -> dict:
    return dom_node(
        "div",
        "card-wrap",
        {"mid": mid, "action-type": "feed_list_item"},
        [
            dom_node("div", "from", children=[
                dom_node("a", attrs={"href": f"//weibo.com/88/{mid}"}),
            ]),
            *children,
        ],
        throw_query=throw_query,
    )


def test_page_scripts_read_uid_flag_cards_and_pager():
    result = run_scripts()

    assert result["uidResults"] == [
        {"value": {"exists": True, "truthy": True}, "leaked": False},
        {"value": {"exists": True, "truthy": False}, "leaked": False},
        {"value": {"exists": True, "truthy": False}, "leaked": False},
        {"value": {"exists": True, "truthy": True}, "leaked": False},
        {"value": {"exists": False, "truthy": False}, "leaked": False},
    ]
    assert result["ua"] == "SyntheticAgent/1"
    assert result["bottom"] is False
    assert result["search"]["cards"] == [
        {"mid": "525", "uid": "88", "mblogid": "Abc12", "video_only": False},
    ]
    assert result["search"]["current_text"] == "2"
    assert result["search"]["page_info"] == "共50页/500条"
    assert result["search"]["next_disabled"] is True
    assert result["search"]["max_page"] == 50
    assert result["search"]["has_pager"] is True
    assert result["search"]["no_results"] is True
    assert "secret-uid" not in json.dumps(result["search"])


def test_max_page_comes_from_pager_numbers_when_page_info_is_absent():
    # #217：不足 50 页的时间窗页面可能没有 page-info，最大页仍从分页控件的页码读取。
    result = run_scripts(pageInfo="", pageLink="12")

    assert result["search"]["page_info"] == ""
    assert result["search"]["max_page"] == 12


@pytest.mark.parametrize(
    ("body_text", "expected"),
    [
        ("推荐 抱歉，未找到相关结果。 热门微博", True),
        ("找到0条结果，部分相似结果已省略，您可以点击查看全部搜索结果", True),
        ("青岛旅游 第1页", False),
    ],
)
def test_page_script_recognizes_both_no_result_markers(body_text, expected):
    # #215：nodup=1 与时间窗的无结果页是“抱歉，未找到相关结果。”。
    assert run_scripts(body_text)["search"]["no_results"] is expected


def test_no_result_marker_ignores_recommended_cards_and_rejects_pager():
    page = dom_page(
        [card("11"), card("12")], no_results=True, has_pager=False,
        next_disabled=None, max_page=None, info="", current="",
    )
    snapshot = classify_search_page(page, page_number=1)
    assert snapshot.cards == []
    assert snapshot.stop_detail == "no_results"
    assert snapshot.has_more is False
    with pytest.raises(WeiboSearchPageInvalid):
        classify_search_page(dom_page([card("11")], no_results=True), page_number=1)
    with pytest.raises(WeiboSearchPageInvalid):
        classify_search_page(
            dom_page([card("11")], no_results=True, has_pager=False, next_disabled=None,
                     max_page=None, info="", current=""),
            page_number=2,
        )


def test_search_url_is_desktop_nodup_without_a_page_number():
    url = search_url("青岛旅游")

    assert url.startswith("https://s.weibo.com/weibo?q=")
    assert url.endswith("&nodup=1")
    assert "page=" not in url


def card(mid: str, *, uid: str = "88", mblogid: str = "Abc") -> dict:
    return {"mid": mid, "uid": uid, "mblogid": mblogid}


def dom_page(
    cards: list,
    *,
    current: str = "1",
    info: str = "共2页/20条",
    has_pager: bool = True,
    next_disabled: bool | None = False,
    max_page: int | None = 2,
    no_results: bool = False,
) -> dict:
    return {
        "cards": cards,
        "has_pager": has_pager,
        "current_text": current,
        "page_info": info,
        "next_disabled": next_disabled,
        "max_page": max_page,
        "no_results": no_results,
    }


class Locator:
    def __init__(self, page: Page, selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> Locator:
        return self

    async def count(self) -> int:
        return 1 if self.page.visible.get(self.selector) else 0

    async def is_visible(self) -> bool:
        return bool(self.page.visible.get(self.selector))

    async def click(self) -> None:
        self.page.trace.append(("click", self.selector))
        if self.selector == NEXT:
            self.page.advance()


class Navigation:
    async def __aenter__(self) -> Navigation:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class Page:
    def __init__(self, states: list[dict]) -> None:
        self.states = states or [dom_page([])]
        self.index = 0
        self.url = HOME_URL
        self.visible: dict[str, bool] = {}
        self.redirect = ""
        self.freeze_advance = False
        self.trace: list[tuple] = []
        self.gotos: list[str] = []
        self.uid = {"exists": True, "truthy": True}
        self.context = None
        # 短文本块快照（runtime.visible_text 脚本的返回值）。
        self.text_blocks: list[dict] = []

    def on(self, event: str, callback) -> None:
        return None

    def locator(self, selector: str) -> Locator:
        return Locator(self, selector)

    def expect_navigation(self, **kwargs) -> Navigation:
        return Navigation()

    async def evaluate(self, script: str, arg=None):
        if SHORT_TEXT_BLOCKS_MARKER in script:
            assert "div.card-wrap" in arg["userContent"]
            return list(self.text_blocks)
        if "feed_list_item" in script:
            return self.states[self.index]
        if "$CONFIG" in script:
            return self.uid
        if "userAgent" in script:
            return "TestAgent"
        if "scrollHeight" in script:
            return True
        return {}

    async def wait_for_timeout(self, timeout: int) -> None:
        return None

    async def goto(self, url: str, **kwargs) -> None:
        self.gotos.append(url)
        if url == HOME_URL and self.redirect:
            self.url = self.redirect
        else:
            self.url = url

    def advance(self) -> None:
        if self.freeze_advance:
            return
        if self.index + 1 < len(self.states):
            self.index += 1
        self.url = f"https://s.weibo.com/weibo?q=x&nodup=1&page={self.index + 1}"


class Context:
    def __init__(self, page: Page) -> None:
        self.pages = [page]
        page.context = self

    def on(self, event: str, callback) -> None:
        assert event == "page"


def events_of(state_path, kind: str) -> list[dict]:
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    return [event["details"] for event in payload["events"] if event["type"] == kind]


def ledger_lines(tmp_path) -> list[dict]:
    path = tmp_path / "behavior.content_visits.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def install_scroll(monkeypatch, page: Page) -> None:
    async def fake_scroll(target, profile, **kwargs):
        target.trace.append(("scroll", profile.name, kwargs.get("intent")))

    monkeypatch.setattr(
        "trippostcollect.platforms.weibo.search_page.human_scroll",
        fake_scroll,
    )


def bind_state(monkeypatch, tmp_path):
    state_path = tmp_path / "state.json"
    state_path.write_text('{"events": []}', encoding="utf-8")
    monkeypatch.setenv("TRIPPOSTCOLLECT_EXECUTION_STATE_PATH", str(state_path))
    monkeypatch.setenv("TRIPPOSTCOLLECT_HUMAN_BEHAVIOR_EVIDENCE", str(tmp_path / "behavior.json"))
    monkeypatch.delenv("TRIPPOSTCOLLECT_DB_PATH", raising=False)
    monkeypatch.delenv("TRIPPOSTCOLLECT_RESUME_IDENTITIES_PATH", raising=False)
    monkeypatch.setenv("TRIPPOSTCOLLECT_DISCOVERY_TOP_REFRESH_MAX_PAGES", "4")
    monkeypatch.setenv("TRIPPOSTCOLLECT_DISCOVERY_SOURCE_EXHAUSTED", "1")
    return state_path


def prepare(monkeypatch, tmp_path, states: list[dict], *, keyword: str = "青岛旅游"):
    state_path = bind_state(monkeypatch, tmp_path)
    page = Page(states)
    page.url = "https://s.weibo.com/weibo?q=qingdao&nodup=1"
    context = Context(page)
    crawler = make_crawler(settings(KEYWORDS=keyword, START_PAGE=9, CRAWLER_MAX_SLEEP_SEC=0))
    capture = WeiboPageCapture.open(context)
    capture.install(page)
    capture.begin_navigation()
    crawler.context_page = page
    crawler.browser_context = context
    crawler._capture = capture
    crawler._opened_keyword = keyword
    opened: list[str] = []

    async def fake_open(candidate):
        opened.append(candidate.mid)

    crawler.detail_pages = WeiboDetailPages(capture, page)
    crawler.detail_pages.open_from_search = fake_open
    return crawler, page, state_path, opened, capture


async def search(monkeypatch, tmp_path, states):
    crawler, page, state_path, opened, capture = prepare(monkeypatch, tmp_path, states)
    await install_scroll(monkeypatch, page)
    try:
        await crawler.search()
    finally:
        await capture.aclose()
    return crawler, page, state_path, opened


@pytest.mark.asyncio
async def test_logged_in_homepage_opens_desktop_search(monkeypatch, tmp_path):
    state_path = bind_state(monkeypatch, tmp_path)
    page = Page([dom_page([])])
    context = Context(page)
    crawler = make_crawler(settings())
    crawler.context_page = page
    crawler.browser_context = context
    seen = {}

    async def behavior(target, platform):
        seen["behavior"] = (target.url, platform)

    async def client(_proxy):
        seen["client"] = True
        return None

    crawler.ports = replace(crawler.ports, run_required_human_behavior=behavior)
    crawler.create_weibo_client = client
    crawler.search = _async_marker(seen, "search")
    try:
        await crawler._run_after_browser_ready(None)
    finally:
        await crawler._close_capture()

    assert page.gotos[0] == HOME_URL
    assert page.gotos[1] == search_url("青岛旅游")
    assert "m.weibo.cn" not in "".join(page.gotos)
    assert seen["behavior"][1] == "weibo"
    assert seen["behavior"][0].startswith("https://s.weibo.com/weibo?")
    assert seen["search"] is True
    visits = [line for line in ledger_lines(tmp_path) if line.get("rule") == "weibo.config_uid"]
    assert visits[0]["source"] == "page_state" and visits[0]["stage"] == "login_state"
    assert events_of(state_path, "adaptive_search_stopped") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uid,redirect",
    [
        ({"exists": True, "truthy": False}, ""),
        ({"exists": False, "truthy": False}, ""),
        ({"exists": True, "truthy": True}, "https://passport.weibo.com/sso/signin?entry=miniblog"),
        ({"exists": True, "truthy": True}, "https://passport.weibo.com/visitor/visitor"),
        ({"exists": True, "truthy": True}, "https://weibo.com/visitor"),
    ],
)
async def test_logged_out_passport_or_visitor_does_not_search(monkeypatch, tmp_path, uid, redirect):
    state_path = bind_state(monkeypatch, tmp_path)
    page = Page([dom_page([])])
    page.uid = uid
    page.redirect = redirect
    context = Context(page)
    crawler = make_crawler(settings())
    crawler.context_page = page
    crawler.browser_context = context
    crawler.search = _async_fail("search must not start")
    try:
        await crawler._run_after_browser_ready(None)
    finally:
        await crawler._close_capture()

    assert page.gotos == [HOME_URL]
    stopped = events_of(state_path, "adaptive_search_stopped")
    assert [(item["stop_reason"], item["stop_detail"]) for item in stopped] == [
        ("runtime_failed", "login_required"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,code",
    [("请完成安全验证", "captcha_detected"), ("访问频繁，请稍后再试", "rate_limited")],
)
async def test_visible_verification_or_rate_limit_stops_before_search(monkeypatch, tmp_path, text, code):
    state_path = bind_state(monkeypatch, tmp_path)
    page = Page([dom_page([])])
    page.text_blocks = [{"text": text, "user_content": False}]
    context = Context(page)
    crawler = make_crawler(settings())
    crawler.context_page = page
    crawler.browser_context = context
    crawler.search = _async_fail("search must not start")
    try:
        await crawler._run_after_browser_ready(None)
    finally:
        await crawler._close_capture()

    assert page.gotos == [HOME_URL]
    stopped = events_of(state_path, "adaptive_search_stopped")
    assert stopped[-1]["stop_detail"] == code


class _BlockPage:
    def __init__(self, blocks: list[dict], url: str = "https://s.weibo.com/weibo?q=x&nodup=1") -> None:
        self.blocks = blocks
        self.url = url

    async def evaluate(self, script: str, arg=None):
        assert SHORT_TEXT_BLOCKS_MARKER in script
        return list(self.blocks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocks",
    [
        # 防诈提醒类短正文落在搜索卡片里，包括单独一行。
        [{"text": "不要透露验证码", "user_content": True}],
        [{"text": "需要验证码", "user_content": True}],
        [{"text": "景区访问频繁排队", "user_content": True}],
        # 卡片之外的长段落：超过短块阈值。
        [{"text": "提醒大家：任何人向你索要验证码都是诈骗，" * 3, "user_content": False}],
    ],
)
async def test_card_or_long_text_with_keywords_is_not_blocking(blocks):
    # #253：正文或卡片里出现“验证码”“访问频繁”不判阻断。
    assert await blocking_code_for_page(_BlockPage(blocks)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,code",
    [
        ("请输入验证码", "captcha_detected"),
        ("拖动滑块完成拼图", "captcha_detected"),
        ("您的操作过于频繁，请稍后再试", "rate_limited"),
    ],
)
async def test_short_prompt_outside_cards_is_blocking(text, code):
    blocks = [
        {"text": "不要透露验证码", "user_content": True},
        {"text": text, "user_content": False},
    ]
    assert await blocking_code_for_page(_BlockPage(blocks)) == code


@pytest.mark.asyncio
async def test_blocking_urls_still_win_without_visible_text():
    assert await blocking_code_for_page(_BlockPage([], "https://weibo.com/captcha")) == "captcha_detected"
    assert await blocking_code_for_page(_BlockPage([], "https://weibo.com/sorry")) == "rate_limited"
    assert await blocking_code_for_page(_BlockPage([], "https://passport.weibo.com/visitor")) == "login_required"


def _async_marker(sink: dict, key: str):
    async def marker():
        sink[key] = True

    return marker


def _async_fail(message: str):
    async def marker():
        raise AssertionError(message)

    return marker


@pytest.mark.asyncio
async def test_next_click_advances_and_disabled_last_page_sets_page_cap(monkeypatch, tmp_path):
    states = [
        dom_page([card("11")], current="1", next_disabled=False, max_page=50, info="共50页/500条"),
        dom_page([card("22")], current="2", next_disabled=True, max_page=50, info="共50页/500条"),
    ]
    _crawler, page, state_path, opened = await search(monkeypatch, tmp_path, states)

    assert opened == ["11", "22"]
    assert page.gotos == []
    assert ("scroll", "social_high_risk", "search_page") in page.trace
    assert page.trace.index(("scroll", "social_high_risk", "search_page")) < page.trace.index(("click", NEXT))
    stopped = events_of(state_path, "adaptive_search_stopped")
    assert stopped[-1]["stop_reason"] == "source_exhausted"
    assert stopped[-1]["stop_detail"] == "next_disabled"
    assert stopped[-1]["source_page_info"] == "共50页/500条"
    assert stopped[-1]["source_max_page"] == 50
    assert stopped[-1]["page_cap_reached"] is True
    assert stopped[-1]["source_page"] == 2
    visits = [
        line for line in ledger_lines(tmp_path)
        if line.get("kind") == "visit" and line.get("stage") == "search_results"
    ]
    assert [line["search_page"] for line in visits] == [1, 2]
    assert visits[0]["source"] == "page_state" and visits[0]["rule"] == "weibo.search_cards"
    assert visits[0]["is_target"] is True and visits[0]["has_more"] is True
    assert visits[1]["is_target"] is True and visits[1]["has_more"] is False
    assert visits[0]["search_session"] == visits[1]["search_session"]
    assert visits[0]["filter_signature"] == FILTER_SIGNATURE
    assert stopped[-1]["source_visit_id"] == visits[1]["id"]
    evidence = load_pagination_evidence(state_path)
    assert evidence["stopped"] is True
    assert evidence["stop_reason"] == "source_exhausted"
    assert evidence["stop_detail"] == "next_disabled"
    assert evidence["stop_event"]["source_page_info"] == "共50页/500条"
    assert evidence["stop_event"]["source_max_page"] == 50
    assert evidence["stop_event"]["page_cap_reached"] is True
    assert ("pause", "search_page") in [
        (line.get("kind"), line.get("stage")) for line in ledger_lines(tmp_path)
    ]
    batches = events_of(state_path, "adaptive_batch_completed")
    assert batches and all(item["stagnation_basis"] == "candidate_identity" for item in batches)
    assert "time_window" not in stopped[-1]
    assert all("time_window" not in item for item in batches)


@pytest.mark.asyncio
async def test_single_page_and_no_results_exhaust_without_clicking(monkeypatch, tmp_path):
    _crawler, page, state_path, opened = await search(
        monkeypatch,
        tmp_path,
        [dom_page([card("11")], has_pager=False, next_disabled=None, max_page=None, info="", current="")],
    )
    stopped = events_of(state_path, "adaptive_search_stopped")
    assert opened == ["11"]
    assert page.trace == []
    assert stopped[-1]["stop_detail"] == "single_page"
    assert stopped[-1]["page_cap_reached"] is False
    assert stopped[-1]["source_max_page"] is None
    evidence = load_pagination_evidence(state_path)
    assert evidence["stop_event"]["source_page_info"] == ""
    assert evidence["stop_event"]["source_max_page"] is None
    assert evidence["stop_event"]["page_cap_reached"] is False


@pytest.mark.asyncio
async def test_no_results_stops_without_opening_details(monkeypatch, tmp_path):
    _crawler, page, state_path, opened = await search(
        monkeypatch,
        tmp_path,
        [dom_page([], no_results=True, has_pager=False, next_disabled=None, max_page=None, info="", current="")],
    )

    assert opened == []
    assert page.trace == []
    stopped = events_of(state_path, "adaptive_search_stopped")
    assert stopped[-1]["stop_detail"] == "no_results"
    assert stopped[-1]["page_cap_reached"] is False
    assert stopped[-1]["raw_batch_count"] == 0


@pytest.mark.asyncio
async def test_no_results_page_with_recommended_cards_opens_nothing(monkeypatch, tmp_path):
    # #215：无结果页附带的推荐卡片不是候选，不打开详情，按 no_results 来源耗尽。
    _crawler, page, state_path, opened = await search(
        monkeypatch,
        tmp_path,
        [dom_page([card("11"), card("12"), card("13")], no_results=True, has_pager=False,
                  next_disabled=None, max_page=None, info="", current="")],
    )

    assert opened == []
    assert page.trace == []
    stopped = events_of(state_path, "adaptive_search_stopped")
    assert stopped[-1]["stop_reason"] == "source_exhausted"
    assert stopped[-1]["stop_detail"] == "no_results"
    assert stopped[-1]["raw_batch_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "second",
    [
        dom_page([card("22")], has_pager=False, current="", next_disabled=None, max_page=None, info=""),
        dom_page([], current="2", next_disabled=True, no_results=True),
    ],
)
async def test_later_page_without_pager_or_cards_is_invalid(monkeypatch, tmp_path, second):
    _crawler, page, state_path, opened = await search(
        monkeypatch,
        tmp_path,
        [dom_page([card("11")], next_disabled=False), second],
    )

    assert opened == ["11"]
    assert ("click", NEXT) in page.trace
    stopped = events_of(state_path, "adaptive_search_stopped")
    assert stopped[-1]["stop_reason"] == "runtime_failed"
    assert stopped[-1]["stop_detail"] == "search_page_invalid"


@pytest.mark.asyncio
async def test_click_that_does_not_advance_is_invalid(monkeypatch, tmp_path):
    crawler, page, state_path, opened, capture = prepare(
        monkeypatch,
        tmp_path,
        [
            dom_page([card("11")], next_disabled=False),
            dom_page([card("22")], current="2", next_disabled=True),
        ],
    )
    page.freeze_advance = True
    await install_scroll(monkeypatch, page)
    try:
        await crawler.search()
    finally:
        await capture.aclose()

    assert opened == ["11"]
    stopped = events_of(state_path, "adaptive_search_stopped")
    assert stopped[-1]["stop_detail"] == "search_page_invalid"


@pytest.mark.asyncio
async def test_non_numeric_mid_is_invalid_before_detail(monkeypatch, tmp_path):
    _crawler, _page, state_path, opened = await search(
        monkeypatch,
        tmp_path,
        [dom_page([{"mid": "abc", "uid": "88", "mblogid": "Abc"}])],
    )

    assert opened == []
    stopped = events_of(state_path, "adaptive_search_stopped")
    assert stopped[-1]["stop_detail"] == "search_page_invalid"
    assert events_of(state_path, "candidate_skipped") == []


@pytest.mark.asyncio
async def test_known_ids_are_skipped_before_detail(monkeypatch, tmp_path):
    database = tmp_path / "posts.sqlite"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE web_posts (platform_key TEXT, platform_post_id TEXT, canonical_url TEXT)"
        )
        connection.execute("INSERT INTO web_posts VALUES ('weibo', '100', NULL)")
    resume = tmp_path / "resume.json"
    resume.write_text(json.dumps(["200"]), encoding="utf-8")
    crawler, _page, state_path, opened, capture = prepare(
        monkeypatch,
        tmp_path,
        [dom_page(
            [card("100"), card("200"), card("300"), card("300")],
            has_pager=False,
            next_disabled=None,
            max_page=None,
            info="",
            current="",
        )],
    )
    monkeypatch.setenv("TRIPPOSTCOLLECT_DB_PATH", str(database))
    monkeypatch.setenv("TRIPPOSTCOLLECT_RESUME_IDENTITIES_PATH", str(resume))
    await install_scroll(monkeypatch, _page)
    try:
        await crawler.search()
    finally:
        await capture.aclose()

    assert opened == ["300"]
    assert events_of(state_path, "adaptive_search_stopped")[-1]["stop_detail"] == "single_page"


@pytest.mark.asyncio
async def test_missing_time_link_is_skipped_without_mobile_detail(monkeypatch, tmp_path):
    monkeypatch.setattr(detail_mod, "DETAIL_RETRY_PAUSE_SECONDS", 0)
    monkeypatch.setattr(detail_mod.random, "uniform", lambda a, b: 0.0)
    crawler, page, state_path, _opened, capture = prepare(
        monkeypatch,
        tmp_path,
        [dom_page([card("11")], has_pager=False, next_disabled=None, max_page=None, info="", current="")],
    )
    crawler.detail_pages = WeiboDetailPages(capture, page)
    await install_scroll(monkeypatch, page)
    try:
        await crawler.search()
    finally:
        await capture.aclose()

    skipped = events_of(state_path, "candidate_skipped")
    assert skipped[-1]["identity"] == "11"
    assert skipped[-1]["error_code"] == "detail_card_missing"
    assert page.gotos == []
    assert "m.weibo.cn" not in page.url


def test_first_page_without_zero_result_text_is_invalid():
    with pytest.raises(WeiboSearchPageInvalid):
        classify_search_page(
            dom_page([], no_results=False, has_pager=False, next_disabled=None, current="", info="", max_page=None),
            page_number=1,
        )


def test_search_card_script_video_only_on_fake_dom():
    # #227：非转发、自身有视频标记、且没有图片列表，才是纯视频。三种可见标记再加 fl_h5_video 各测一张。
    cards = [
        feed_card("101", [dom_node("div", "media media-video-a")]),
        feed_card("102", [dom_node("div", "WB_video_h5")]),
        feed_card("103", [dom_node("video")]),
        feed_card("104", [dom_node("div", attrs={"node-type": "fl_h5_video"})]),
        feed_card("105", [dom_node("div", "media-piclist")]),
        feed_card("106", [dom_node("ul", attrs={"node-type": "fl_pic_list"})]),
        feed_card("107", [
            dom_node("div", "media-video-a"),
            dom_node("div", "media-piclist"),
        ]),
        feed_card("108", [dom_node(
            "div", "card-comment", children=[dom_node("div", "WB_video_h5")],
        )]),
        feed_card("109", [
            dom_node("video"),
            dom_node("div", "card-comment"),
        ]),
        feed_card("110", []),
    ]
    result = run_card_dom(cards)
    parsed = result["cards"]
    assert [item["mid"] for item in parsed] == [str(mid) for mid in range(101, 111)]
    assert [item["video_only"] for item in parsed] == [
        True, True, True, True, False, False, False, False, False, False,
    ]
    for item in parsed:
        assert set(item) == {"mid", "uid", "mblogid", "video_only"}
        assert item["uid"] == "88"
        assert item["mblogid"] == item["mid"]


def test_search_card_script_video_probe_error_stays_false():
    result = run_card_dom([
        feed_card("201", [dom_node("div", "media-video-a")], throw_query=True),
    ])
    card_row = result["cards"][0]
    assert card_row["mid"] == "201"
    assert card_row["uid"] == "88"
    assert card_row["video_only"] is False
    assert set(card_row) == {"mid", "uid", "mblogid", "video_only"}


def test_classify_accepts_only_strict_true_video_only():
    page = dom_page(
        [
            card("11"),
            {**card("12"), "video_only": True},
            {**card("13"), "video_only": "true"},
            {**card("14"), "video_only": 1},
            {**card("15"), "video_only": None},
        ],
        has_pager=False,
        next_disabled=None,
        max_page=None,
        info="",
        current="",
    )
    snapshot = classify_search_page(page, page_number=1)
    assert [item.video_only for item in snapshot.cards] == [False, True, False, False, False]
    assert snapshot.stop_detail == "single_page"


@pytest.mark.asyncio
async def test_video_only_card_is_seen_without_opening_or_counting_valid(monkeypatch, tmp_path):
    state = dom_page(
        [
            card("11"),
            {**card("12", mblogid="Vid12"), "video_only": True},
            {**card("13"), "video_only": "true"},
            {**card("14"), "video_only": 1},
        ],
        has_pager=False,
        next_disabled=None,
        max_page=None,
        info="",
        current="",
    )
    _crawler, _page, state_path, opened = await search(monkeypatch, tmp_path, [state])
    assert opened == ["11", "13", "14"]
    stopped = events_of(state_path, "adaptive_search_stopped")[-1]
    assert stopped["stop_reason"] == "source_exhausted"
    assert stopped["stop_detail"] == "single_page"
    assert stopped["batch_complete"] is True
    assert stopped["valid_new_count"] == 0
    assert stopped["candidate_identities"] == ["12"]
    assert stopped["skipped_reason_counts"] == {"video_card": 1, "no_record": 3}
    assert events_of(state_path, "candidate_skipped") == []
    visits = [line for line in ledger_lines(tmp_path) if line.get("kind") == "visit"]
    assert [line["stage"] for line in visits if line.get("stage") in {"note_detail", "creator_profile"}] == []
    search_visits = [line for line in visits if line.get("stage") == "search_results"]
    assert search_visits[-1]["items"] == [
        {"id": "11"}, {"id": "12"}, {"id": "13"}, {"id": "14"},
    ]
    assert "video_only" not in json.dumps(search_visits[-1]["items"])
