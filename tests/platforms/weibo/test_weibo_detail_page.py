"""#211 微博详情：假页面、假新标签、假 show/sideUser。不访问平台、不启动浏览器。"""

from __future__ import annotations

import asyncio

import json
import sqlite3
from dataclasses import replace
from io import BytesIO
from pathlib import Path

from PIL import Image
import httpx
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
import pytest

from support.page_events import FakeContext, FakePage
from support.weibo_adapter import crawler as make_crawler
from support.weibo_adapter import settings
from trippostcollect.artifacts.image_candidates import content_image_candidates
from trippostcollect.platforms.weibo import detail_page as detail_mod
from trippostcollect.platforms.weibo.detail_page import (
    AUTHOR_PROFILE_MISSING,
    DETAIL_CARD_MISSING,
    DETAIL_CONTENT_EMPTY,
    DETAIL_SHOW_MISSING,
    DETAIL_TAB_NOT_OPENED,
    DETAIL_UNAVAILABLE,
    LOGIN_REQUIRED,
    RATE_LIMITED,
    BLOCKED_OR_FORBIDDEN,
    WeiboDetailPages,
    WeiboOpened,
)
from trippostcollect.platforms.weibo.models import (
    PlatformRuntimeError,
    WeiboDetailFetchError,
    WeiboImageDownloadError,
)
from trippostcollect.platforms.weibo.parser import CREATED_AT_UNPARSEABLE
from trippostcollect.platforms.weibo.search_page import WeiboPageCapture, WeiboSearchCandidate
from trippostcollect.records.formal import validate_formal_record
from trippostcollect.runtime.visible_text import SHORT_TEXT_BLOCKS_SCRIPT


SHOW = "https://weibo.com/ajax/statuses/show?id=525&isGetLongText=true"
SIDE = "https://weibo.com/ajax/side/cards/sideUser?id=88"
SHOW_OTHER = "https://weibo.com/ajax/statuses/show?id=999&isGetLongText=true"
SHOW_MBLOGID = "https://weibo.com/ajax/statuses/show?id=Abc12&isGetLongText=true"
CREATED = "Sat Jun 14 12:00:00 +0800 2025"


def _png() -> bytes:
    output = BytesIO()
    Image.new("RGB", (4, 3), color="green").save(output, format="PNG")
    return output.getvalue()


def show_body(mid: str = "525", *, user_id: int = 88, text: str = "青岛栈桥", **extra) -> dict:
    payload = {
        "idstr": mid,
        "mid": mid,
        "mblogid": "Abc12",
        "created_at": CREATED,
        "text_raw": text,
        "attitudes_count": 1,
        "comments_count": 2,
        "reposts_count": 0,
        "pic_ids": ["pid-1"],
        "pic_infos": {
            "pid-1": {
                "type": "pic",
                "largest": {"url": "https://wx1.sinaimg.cn/large/pid-1.jpg"},
            }
        },
        "user": {"id": user_id},
    }
    payload.update(extra)
    return payload


def side_body(user_id: int = 88, **extra) -> dict:
    user = {
        "id": user_id,
        "screen_name": "海边",
        "followers_count": 10,
        "friends_count": 4,
        "statuses_count": 6,
        "description": "简介",
        "verified": True,
        "verified_type": 0,
        "verified_type_ext": 2,
        "verified_reason": "个人",
        "avatar_hd": "https://wx1.sinaimg.cn/avatar.jpg",
        "gender": "m",
        "location": "山东",
    }
    user.update(extra)
    return {"ok": 1, "data": {"user": user}}


class Locator:
    def __init__(self, page: "SearchPage", selector: str, index: int | None = None):
        self.page = page
        self.selector = selector
        self.index = index

    def _links(self):
        if "div.from a" not in self.selector or self.page.mid not in self.selector:
            return []
        return [self.page]

    async def count(self):
        return len(self._links())

    def nth(self, index: int):
        return Locator(self.page, self.selector, index)

    async def get_attribute(self, name: str):
        if name != "href" or not self._links():
            return None
        return self.page.href

    async def is_visible(self):
        return bool(self._links())

    async def click(self, timeout=None):
        self.page.clicks += 1
        detail = self.page.context.new_page(self.page.detail_url)
        detail.payloads = list(self.page.payloads_for(self.page.clicks))
        self.page.opened = detail


class SearchPage(FakePage):
    def __init__(self, dom: dict):
        super().__init__("https://s.weibo.com/weibo?q=qingdao&nodup=1")
        self.dom = dom
        self.mid = dom["cards"][0]["mid"] if dom.get("cards") else "525"
        self.href = "//weibo.com/88/Abc12"
        self.detail_url = "https://weibo.com/88/Abc12"
        self.clicks = 0
        self.opened = None
        self.context = None
        self.closed = False
        self._plans: list[list[dict]] = []

    def payloads_for(self, click_index: int) -> list[dict]:
        if not self._plans:
            return []
        index = min(click_index, len(self._plans)) - 1
        return list(self._plans[index])

    def plan(self, *rounds: list[dict]):
        self._plans = [list(round_) for round_ in rounds]

    def locator(self, selector: str):
        return Locator(self, selector)

    def is_closed(self):
        return self.closed

    async def wait_for_timeout(self, timeout: int):
        return None

    async def bring_to_front(self):
        return None

    async def evaluate(self, script: str, arg=None):
        if "feed_list_item" in script:
            return self.dom
        if "userAgent" in script:
            return "SyntheticAgent/1"
        if "$CONFIG" in script:
            return {"exists": True, "truthy": True}
        if "scrollHeight" in script:
            return True
        return {}


def _detail_load(page: FakePage):
    page.closed = False

    async def wait_for_load_state(state, timeout=None):
        for spec in list(getattr(page, "payloads", []) or []):
            request = page.request("GET", spec["url"], resource_type="xhr")
            if spec.get("failure"):
                page.fail(request, str(spec["failure"]))
                continue
            kwargs: dict = {"status": spec.get("status", 200)}
            if spec.get("body_error") is not None:
                kwargs["body_error"] = spec["body_error"]
                kwargs["body"] = spec.get("body", b"")
            elif "body" in spec and "json" not in spec:
                kwargs["body"] = spec["body"]
            else:
                kwargs["body"] = json.dumps(spec["json"]).encode()
            page.respond(request, **kwargs)
        page.payloads = []

    async def wait_for_timeout(timeout):
        return None

    async def goto(url, wait_until=None, timeout=None):
        page.url = url
        page.gotos.append(url)
        return type("Nav", (), {"status": getattr(page, "nav_status", 200)})()

    async def close():
        page.closed = True

    def is_closed():
        return page.closed

    page.gotos = []
    page.nav_status = 200
    page.wait_for_load_state = wait_for_load_state
    page.wait_for_timeout = wait_for_timeout
    page.goto = goto
    page.close = close
    page.is_closed = is_closed
    return page


class Context(FakeContext):
    # 详情标签的短文本块快照（runtime.visible_text 脚本的返回值）。
    detail_text_blocks: list[dict] = []

    def new_page(self, url: str = "about:blank", *, page: FakePage | None = None) -> FakePage:
        opened = super().new_page(url, page=page)
        opened.url = url
        opened.state[SHORT_TEXT_BLOCKS_SCRIPT] = list(self.detail_text_blocks)
        return _detail_load(opened)


def _candidate() -> WeiboSearchCandidate:
    return WeiboSearchCandidate(mid="525", uid="88", mblogid="Abc12")


def _bind(monkeypatch, tmp_path) -> tuple[SearchPage, WeiboPageCapture, object]:
    monkeypatch.setenv("TRIPPOSTCOLLECT_HUMAN_BEHAVIOR_EVIDENCE", str(tmp_path / "behavior.json"))
    monkeypatch.setenv("TRIPPOSTCOLLECT_EXECUTION_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.delenv("TRIPPOSTCOLLECT_DB_PATH", raising=False)
    monkeypatch.delenv("TRIPPOSTCOLLECT_RESUME_IDENTITIES_PATH", raising=False)
    monkeypatch.setenv("TRIPPOSTCOLLECT_STRIP_AUTHOR_AVATARS", "1")
    (tmp_path / "state.json").write_text('{"events": []}', encoding="utf-8")
    monkeypatch.setattr(detail_mod.random, "uniform", lambda a, b: 0.0)
    monkeypatch.setattr(detail_mod, "DETAIL_RETRY_PAUSE_SECONDS", 0)
    monkeypatch.setattr(detail_mod, "DETAIL_RESPONSE_TIMEOUT_SECONDS", 0.3)
    dom = {
        "cards": [{"mid": "525", "uid": "88", "mblogid": "Abc12"}],
        "has_pager": False,
        "current_text": "",
        "page_info": "",
        "next_disabled": None,
        "max_page": None,
        "no_results": False,
    }
    page = SearchPage(dom)
    context = Context()
    page.context = context
    capture = WeiboPageCapture.open(context)
    capture.install(page)
    capture.begin_navigation()
    return page, capture, context


def _events(tmp_path: Path, kind: str) -> list[dict]:
    payload = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    return [event["details"] for event in payload["events"] if event["type"] == kind]


def _visits(tmp_path: Path) -> list[dict]:
    path = tmp_path / "behavior.content_visits.jsonl"
    return [
        item for item in (
            json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("{")
        )
        if item.get("id")
    ]


@pytest.mark.asyncio
async def test_click_captures_matching_show_and_side_user(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan([{
        "url": SHOW,
        "json": show_body(),
    }, {
        "url": "https://weibo.com/ajax/statuses/show?id=999",
        "json": show_body("999", user_id=7, text="其他"),
    }, {
        "url": SIDE,
        "json": side_body(),
    }, {
        "url": "https://weibo.com/ajax/side/cards/sideUser?id=7",
        "json": side_body(7, screen_name="别人"),
    }])
    # 不匹配的响应先到。
    page._plans[0] = [page._plans[0][1], page._plans[0][3], page._plans[0][0], page._plans[0][2]]
    try:
        opened = await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()

    assert page.clicks == 1
    assert opened.record["note_id"] == "525"
    assert opened.record["nickname"] == "海边"
    assert opened.record["author_platform_id"] == "88"
    assert "别人" not in json.dumps(opened.record)
    assert "其他" not in opened.record["content"]
    refs = opened.record["content_visit_refs"]
    visits = {line["id"]: line for line in _visits(tmp_path)}
    detail = visits[refs["note_detail"]]
    author = visits[refs["creator_profile"]]
    assert detail["rule"] == "weibo.statuses_show"
    assert detail["source"] == "page_response"
    assert detail["stage"] == "note_detail"
    assert detail["page_role"] == "detail"
    assert detail["subject_id"] == "525"
    assert author["rule"] == "weibo.side_user"
    assert author["stage"] == "creator_profile"
    assert author["page_role"] == "detail"
    assert author["subject_id"] == "88"
    assert author["trigger"] == detail["trigger"]
    trigger = visits[detail["trigger"]]
    assert trigger["action"] == "click_card"
    assert trigger["target"]["mid"] == "525"
    assert page.opened.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,code",
    [(401, LOGIN_REQUIRED), (403, LOGIN_REQUIRED), (429, RATE_LIMITED), (418, BLOCKED_OR_FORBIDDEN)],
)
async def test_show_blocking_status_is_runtime(monkeypatch, tmp_path, status, code):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan([{"url": SHOW, "status": status, "json": {"ok": 0}}])
    try:
        with pytest.raises(WeiboDetailFetchError) as exc_info:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert exc_info.value.runtime_blocking is True
    assert exc_info.value.code == code
    assert exc_info.value.attempts == 1
    assert page.clicks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url,code",
    [
        ("https://passport.weibo.com/sso/signin", LOGIN_REQUIRED),
        ("https://weibo.com/visitor", LOGIN_REQUIRED),
        ("https://weibo.com/captcha", "captcha_detected"),
    ],
)
async def test_detail_tab_login_or_verify_is_runtime(monkeypatch, tmp_path, url, code):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.detail_url = url
    page.plan([{"url": SHOW, "json": show_body()}])
    try:
        with pytest.raises(WeiboDetailFetchError) as exc_info:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert exc_info.value.runtime_blocking is True
    assert exc_info.value.code == code
    assert page.clicks == 1


@pytest.mark.asyncio
async def test_detail_tab_short_verify_prompt_is_runtime(monkeypatch, tmp_path):
    page, capture, context = _bind(monkeypatch, tmp_path)
    context.detail_text_blocks = [{"text": "请完成安全验证", "user_content": False}]
    page.plan([{"url": SHOW, "json": show_body()}])
    try:
        with pytest.raises(WeiboDetailFetchError) as exc_info:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert exc_info.value.runtime_blocking is True
    assert exc_info.value.code == "captcha_detected"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "周末去青岛栈桥，游客访问频繁，排队很久。景区广播一直提醒：任何人索要短信验证码都是诈骗，请勿透露。",
        "需要验证码",
    ],
)
async def test_detail_body_mentioning_verification_code_is_not_runtime(monkeypatch, tmp_path, text):
    # #253：详情正文里的“验证码”“访问频繁”不判阻断。长段落靠长度；卡片内的短独立段落靠 user_content。
    page, capture, context = _bind(monkeypatch, tmp_path)
    context.detail_text_blocks = [
        {
            "text": text,
            "user_content": text == "需要验证码",
        },
    ]
    page.plan([{"url": SHOW, "json": show_body()}, {"url": SIDE, "json": side_body()}])
    try:
        opened = await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert opened.record is not None
    assert opened.record["note_id"] == "525"


@pytest.mark.asyncio
async def test_missing_show_or_side_user_retries_then_skips(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan([], [], [])
    crawler = make_crawler(settings(CRAWLER_MAX_SLEEP_SEC=0, ENABLE_GET_MEIDAS=False))
    crawler.context_page = page
    crawler._capture = capture
    crawler._opened_keyword = "青岛旅游"
    crawler.detail_pages = WeiboDetailPages(capture, page)
    try:
        await crawler.search()
    finally:
        await capture.aclose()
    skipped = _events(tmp_path, "candidate_skipped")
    assert skipped[-1]["error_code"] == DETAIL_SHOW_MISSING
    assert skipped[-1]["attempts"] == 3
    assert skipped[-1]["identity"] == "525"
    assert page.clicks == 3
    assert _events(tmp_path, "adaptive_search_stopped")[-1]["stop_detail"] == "single_page"


@pytest.mark.asyncio
async def test_missing_side_user_retries(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan(
        [{"url": SHOW, "json": show_body()}],
        [{"url": SHOW, "json": show_body()}],
        [{"url": SHOW, "json": show_body()}],
    )
    try:
        with pytest.raises(WeiboDetailFetchError) as exc_info:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert exc_info.value.code == AUTHOR_PROFILE_MISSING
    assert exc_info.value.attempts == 3
    assert exc_info.value.runtime_blocking is False


@pytest.mark.asyncio
async def test_missing_card_link_is_a_candidate_failure(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.mid = "other"
    try:
        with pytest.raises(WeiboDetailFetchError) as exc_info:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert exc_info.value.code == DETAIL_CARD_MISSING
    assert exc_info.value.attempts == 3


@pytest.mark.asyncio
async def test_empty_body_is_not_retried(monkeypatch, tmp_path):
    """#256：本帖 show 已对上 ID，正文为空是确定的，不重开。"""

    page, capture, _context = _bind(monkeypatch, tmp_path)
    empty = show_body(text="  ")
    page.plan([{"url": SHOW, "json": empty}, {"url": SIDE, "json": side_body()}])
    try:
        with pytest.raises(WeiboDetailFetchError) as exc_info:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert exc_info.value.code == DETAIL_CONTENT_EMPTY
    assert exc_info.value.attempts == 1
    assert exc_info.value.retryable is False
    assert page.clicks == 1


@pytest.mark.asyncio
async def test_unparseable_created_at_is_not_retried(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan([{
        "url": SHOW,
        "json": show_body(**{"created_at": "not-a-date"}),
    }, {
        "url": SIDE,
        "json": side_body(),
    }])
    try:
        with pytest.raises(WeiboDetailFetchError) as exc_info:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert exc_info.value.code == CREATED_AT_UNPARSEABLE
    assert exc_info.value.attempts == 1
    assert page.clicks == 1


@pytest.mark.asyncio
async def test_search_writes_jsonl_manifest_and_cdn_ledger(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan([
        {"url": SHOW, "json": show_body(text="青岛栈桥一日")},
        {"url": SIDE, "json": side_body()},
    ])
    png = _png()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["referer"] == "https://weibo.com/"
        assert "cookie" not in {key.lower() for key in request.headers}
        return httpx.Response(200, content=png, request=request)

    crawler = make_crawler(settings(
        SAVE_DATA_PATH=str(tmp_path),
        ENABLE_GET_MEIDAS=True,
        CRAWLER_MAX_SLEEP_SEC=0,
    ))
    crawler.context_page = page
    crawler._capture = capture
    crawler._opened_keyword = "青岛旅游"
    crawler.source_keyword = "青岛旅游"
    crawler.detail_pages = WeiboDetailPages(capture, page)
    crawler.wb_client = detail_mod_client(crawler, handler)
    try:
        await crawler.search()
    finally:
        await capture.aclose()

    jsonl = next((tmp_path / "weibo" / "jsonl").glob("*.jsonl"))
    record = json.loads(jsonl.read_text(encoding="utf-8").splitlines()[0])
    validation = validate_formal_record(
        "weibo", record, set(), content_image_candidates=content_image_candidates,
    )
    assert validation["valid"] is True, validation["reasons"]
    manifest = [
        json.loads(line)
        for line in (tmp_path / "weibo" / "image_manifest.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert manifest[0]["source_asset_key"] == "weibo:pid:pid-1"
    assert manifest[0]["fetch_status"] == "downloaded"
    images = [
        line for line in _visits(tmp_path)
        if line.get("kind") == "visit" and line.get("source") == "cdn_direct"
    ]
    assert images[0]["rule"] == "weibo.content_image"
    assert images[0]["asset_key"] == "weibo:pid:pid-1"
    assert images[0]["sha256"]
    assert record["content_visit_refs"]["images"] == [images[0]["id"]]
    assert "avatar" not in json.dumps(record)


def detail_mod_client(crawler, handler):
    from trippostcollect.platforms.weibo.client import WeiboClient

    ports = replace(
        crawler.ports.client,
        make_async_client=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return WeiboClient(user_agent="SyntheticAgent/1", ports=ports, timeout=5)


@pytest.mark.asyncio
async def test_navigate_captures_show_and_side_user(monkeypatch, tmp_path):
    page, capture, context = _bind(monkeypatch, tmp_path)
    context.nav_payloads = [{
        "url": SHOW,
        "json": show_body(),
    }, {
        "url": SIDE,
        "json": side_body(),
    }]

    def new_page(url="about:blank", *, page=None):
        opened = _detail_load(FakeContext.new_page(context, url, page=page))
        opened.payloads = list(context.nav_payloads)
        return opened

    context.new_page = new_page
    pages = WeiboDetailPages(capture, page)
    opened = await pages.open_by_navigate("https://weibo.com/88/525")
    record = opened.record
    assert record["note_id"] == "525"
    assert record["author_platform_id"] == "88"
    assert record["author_followers_source"] == "detail_side_user"
    assert record["note_url"] == "https://weibo.com/88/Abc12"
    visits = {
        line["id"]: line
        for line in _visits(tmp_path)
        if line.get("kind") == "visit"
    }
    detail = visits[record["content_visit_refs"]["note_detail"]]
    author = visits[record["content_visit_refs"]["creator_profile"]]
    assert detail["rule"] == "weibo.statuses_show"
    assert detail["source"] == "page_response"
    assert author["rule"] == "weibo.side_user"
    assert author["page_role"] == detail["page_role"] == "detail"
    assert author["subject_id"] == "88"
    assert author["trigger"] == detail["trigger"]
    trigger = next(line for line in _visits(tmp_path) if line["id"] == detail["trigger"])
    assert trigger["action"] == "navigate"
    assert capture.channel.ledger.mode == "discovery"


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "code"), [(401, LOGIN_REQUIRED), (403, LOGIN_REQUIRED), (429, RATE_LIMITED)])
async def test_navigate_blocking_status_is_runtime(monkeypatch, tmp_path, status, code):
    page, capture, context = _bind(monkeypatch, tmp_path)

    def new_page(url="about:blank", *, page=None):
        opened = _detail_load(FakeContext.new_page(context, url, page=page))
        opened.nav_status = status
        return opened

    context.new_page = new_page
    pages = WeiboDetailPages(capture, page)
    with pytest.raises(WeiboDetailFetchError) as raised:
        await pages.open_by_navigate("https://weibo.com/88/525")
    assert raised.value.runtime_blocking is True
    assert raised.value.code == code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "runtime", "retryable"),
    [
        (404, "detail_not_found", False, False),
        (410, "detail_not_found", False, False),
        (500, "detail_navigation_error", False, True),
        (503, "detail_navigation_error", False, True),
        (418, "blocked_or_forbidden", True, False),
        (432, "blocked_or_forbidden", True, False),
        (302, DETAIL_UNAVAILABLE, False, False),
    ],
)
async def test_navigate_status_is_classified(monkeypatch, tmp_path, status, code, runtime, retryable):
    """#255：导航 404/410 记不可得，5xx 可重试，418/432 与 show 同口径判阻断。"""

    page, capture, context = _bind(monkeypatch, tmp_path)

    def new_page(url="about:blank", *, page=None):
        opened = _detail_load(FakeContext.new_page(context, url, page=page))
        opened.nav_status = status
        return opened

    context.new_page = new_page
    pages = WeiboDetailPages(capture, page)
    with pytest.raises(WeiboDetailFetchError) as raised:
        await pages.open_by_navigate("https://weibo.com/88/525")
    await capture.aclose()
    assert raised.value.code == code
    assert raised.value.runtime_blocking is runtime
    if not runtime:
        assert raised.value.retryable is retryable


@pytest.mark.asyncio
async def test_repair_stores_success_subset_and_stops_on_login(monkeypatch, tmp_path):
    page, capture, context = _bind(monkeypatch, tmp_path)
    save = tmp_path / "data"
    save.mkdir()
    crawler = make_crawler(settings(
        CRAWLER_TYPE="detail",
        SAVE_DATA_PATH=str(save),
        WEIBO_SPECIFIED_ID_LIST=("https://weibo.com/88/525", "https://weibo.com/88/526"),
        ENABLE_GET_MEIDAS=False,
    ))
    crawler.context_page = page
    crawler.browser_context = context
    crawler._capture = capture
    crawler.detail_pages = WeiboDetailPages(capture, page)
    crawler.wb_client = None
    opened_pages = []

    def new_page(url="about:blank", *, page=None):
        opened = _detail_load(FakeContext.new_page(context, url, page=page))
        first = not opened_pages
        opened.nav_status = 200 if first else 401
        opened.payloads = [{
            "url": SHOW,
            "json": show_body(),
        }, {
            "url": SIDE,
            "json": side_body(),
        }] if first else []
        opened_pages.append(opened)
        return opened

    context.new_page = new_page
    with pytest.raises(PlatformRuntimeError) as raised:
        await crawler.repair_specified()
    assert raised.value.code == LOGIN_REQUIRED
    assert [item.gotos for item in opened_pages] == [
        ["https://weibo.com/88/525"],
        ["https://weibo.com/88/526"],
    ]
    stored = list(save.rglob("*.jsonl"))
    assert stored
    rows = [
        json.loads(line)
        for line in stored[0].read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [row["note_id"] for row in rows] == ["525"]
    from trippostcollect.artifacts.image_candidates import image_items_for_record
    from trippostcollect.db.bootstrap import bootstrap_connection
    from trippostcollect.db.content import upsert_web_post
    from trippostcollect.records.formal import row_for_record

    with sqlite3.connect(tmp_path / "repair.sqlite") as conn:
        bootstrap_connection(conn, sync_jobs=False)
        row = row_for_record(
            "weibo", rows[0], artifact_dir=str(tmp_path),
            captured_at="2026-11-19T00:00:00+08:00", keyword="青岛旅游",
            image_items_for_record=image_items_for_record,
            ImagePersistenceError=RuntimeError,
        )
        upsert_web_post(conn, row, project_root=tmp_path, media_root=tmp_path / "media")
        found = conn.execute(
            "SELECT platform_post_id, canonical_url FROM web_posts"
        ).fetchall()
    assert found == [("525", "https://weibo.com/88/Abc12")]


@pytest.mark.asyncio
async def test_time_window_round_passes_visit_gate(monkeypatch, tmp_path):
    """#217：假页面跑一轮时间窗 job，账本通过访问门禁，停止证据为来源耗尽。"""

    from trippostcollect.application.collection import load_pagination_evidence
    from trippostcollect.application.reporting import _url_contains_keyword
    from trippostcollect.application.visit_gate import validate_content_visits
    from trippostcollect.platforms.weibo.search_page import search_url
    from trippostcollect.platforms.weibo.time_window import parse_time_window

    window = parse_time_window(
        {"start": "2025-07-01", "end": "2025-07-08"},
        job_key="weibo-window",
    )
    monkeypatch.setenv(
        "TRIPPOSTCOLLECT_TIME_WINDOW",
        json.dumps({"start": "2025-07-01", "end": "2025-07-08"}, separators=(",", ":")),
    )
    monkeypatch.setenv("TRIPPOSTCOLLECT_TIME_WINDOW_JOB_KEY", "weibo-window")
    page, capture, _context = _bind(monkeypatch, tmp_path)
    capture.time_window = window
    capture.begin_navigation()
    page.url = search_url("青岛旅游", window)
    assert _url_contains_keyword(page.url, "青岛旅游") is True
    assert _url_contains_keyword(search_url("青岛旅游"), "青岛旅游") is True
    page.plan([
        {"url": SHOW, "json": show_body(text="青岛栈桥一日")},
        {"url": SIDE, "json": side_body()},
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_png(), request=request)

    crawler = make_crawler(settings(
        SAVE_DATA_PATH=str(tmp_path),
        ENABLE_GET_MEIDAS=True,
        CRAWLER_MAX_SLEEP_SEC=0,
    ))
    crawler.context_page = page
    crawler._capture = capture
    crawler._opened_keyword = "青岛旅游"
    crawler.source_keyword = "青岛旅游"
    crawler.detail_pages = WeiboDetailPages(capture, page)
    crawler.wb_client = detail_mod_client(crawler, handler)
    try:
        await crawler.search()
    finally:
        await capture.aclose()

    stopped = _events(tmp_path, "adaptive_search_stopped")
    assert stopped[-1]["stop_reason"] == "source_exhausted"
    assert stopped[-1]["stop_detail"] == "single_page"
    assert stopped[-1]["page_cap_reached"] is False
    assert stopped[-1]["time_window"] == window.audit()
    batches = _events(tmp_path, "adaptive_batch_completed")
    assert batches[-1]["time_window"] == window.audit()
    evidence = load_pagination_evidence(tmp_path / "state.json")
    assert evidence["stop_reason"] == "source_exhausted"
    assert evidence["stop_event"]["time_window"] == window.audit()
    assert evidence["batches"][-1]["time_window"] == window.audit()
    searches = [
        line for line in _visits(tmp_path)
        if line.get("kind") == "visit" and line.get("stage") == "search_results"
    ]
    assert searches[0]["is_target"] is True
    assert searches[0]["has_more"] is False
    assert searches[0]["filter_signature"] == f"nodup=1;timescope={window.timescope}"
    assert "timescope" in searches[0]["query_keys"]
    record = json.loads(next((tmp_path / "weibo" / "jsonl").glob("*.jsonl")).read_text(encoding="utf-8").splitlines()[0])
    result = validate_content_visits(
        [record],
        [tmp_path / "behavior.content_visits.jsonl"],
        platform="weibo",
        mode="discovery",
        manifests=[tmp_path / "weibo" / "image_manifest.jsonl"],
        stop_event=stopped[-1],
    )
    assert result["content_visit_ok"] is True, result


_EVIDENCE_KEYS = {
    "navigation_status",
    "final_page_kind",
    "show_responses_unmatched",
    "show_request_failures",
    "show_response_pending",
    "waited_seconds",
}
_UNMATCHED_KEYS = {"status", "ok", "id_matched", "body_error"}


@pytest.mark.parametrize(
    ("url", "closed", "kind"),
    [
        ("https://weibo.com/88/525", False, "detail"),
        ("https://www.weibo.com/88/525/", False, "detail"),
        ("https://weibo.com/88/Abc12?from=page", False, "detail"),
        ("https://passport.weibo.com/sso/signin", False, "login"),
        ("https://weibo.com/visitor", False, "login"),
        ("https://visitor.weibo.com/visitor/visitor?a=1", False, "login"),
        ("https://weibo.com/404", False, "error_page"),
        ("https://weibo.com/sorry?code=1", False, "error_page"),
        ("https://weibo.com/error/unavailable", False, "error_page"),
        ("https://weibo.com/pagenotfound", False, "error_page"),
        ("https://s.weibo.com/weibo?q=qingdao&nodup=1", False, "search"),
        ("https://weibo.com/u/88", False, "other"),
        ("https://weibo.com/88", False, "other"),
        ("https://weibo.com/captcha", False, "other"),
        ("http://weibo.com/88/525", False, "other"),
        ("about:blank", False, "other"),
        ("https://weibo.com/88/525", True, "closed"),
        (None, True, "closed"),
        (None, False, None),
        ("", False, None),
    ],
)
def test_classify_final_page_kind(url, closed, kind):
    from trippostcollect.platforms.weibo.detail_page import classify_final_page_kind

    assert classify_final_page_kind(url, closed=closed) == kind


def _assert_evidence_shape(evidence: dict) -> None:
    assert set(evidence) == _EVIDENCE_KEYS
    assert isinstance(evidence["show_request_failures"], int)
    assert not isinstance(evidence["show_request_failures"], bool)
    waited = evidence["waited_seconds"]
    if waited is not None:
        assert isinstance(waited, float)
        assert waited == round(waited, 1)
    for item in evidence["show_responses_unmatched"]:
        assert set(item) == _UNMATCHED_KEYS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        (
            {"url": SHOW_OTHER, "status": 400, "json": {"ok": 0, "text_raw": "BODYMARKER"}},
            {"status": 400, "ok": 0, "id_matched": False, "body_error": ""},
        ),
        (
            {"url": SHOW_OTHER, "status": 404, "json": {"ok": 0}},
            {"status": 404, "ok": 0, "id_matched": False, "body_error": ""},
        ),
        (
            # ok=0 但请求 id 不是本帖：不认领，照旧等满（#251）。
            {"url": SHOW_OTHER, "status": 200, "json": {"ok": 0, "text_raw": "BODYMARKER"}},
            {"status": 200, "ok": 0, "id_matched": False, "body_error": ""},
        ),
        (
            {"url": SHOW_OTHER, "status": 200, "json": {"ok": -100, "text_raw": "BODYMARKER"}},
            {"status": 200, "ok": -100, "id_matched": False, "body_error": ""},
        ),
        (
            {"url": SHOW_OTHER, "status": 200, "json": {"ok": 1, "idstr": "999", "text_raw": "BODYMARKER"}},
            {"status": 200, "ok": 1, "id_matched": False, "body_error": ""},
        ),
        (
            {
                "url": SHOW_OTHER,
                "status": 200,
                "body_error": json.JSONDecodeError("BODYMARKER", "doc", 0),
            },
            {"status": 200, "ok": None, "id_matched": False, "body_error": "JSONDecodeError"},
        ),
    ],
)
async def test_unmatched_show_keeps_detail_show_missing(monkeypatch, tmp_path, spec, expected):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.detail_url = "https://weibo.com/UIDMARKER9F3C/525?token=QUERYMARKER"
    page.plan([spec])
    timeouts: list[float] = []
    original = capture.channel.wait_for

    async def wrapped(rule_name, *, after_seq, predicate, timeout):
        timeouts.append(timeout)
        return await original(rule_name, after_seq=after_seq, predicate=predicate, timeout=timeout)

    capture.channel.wait_for = wrapped
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    exc = raised.value
    assert exc.code == DETAIL_SHOW_MISSING
    assert exc.attempts == 3
    assert exc.retryable is False
    assert exc.runtime_blocking is False
    assert timeouts == [detail_mod.DETAIL_RESPONSE_TIMEOUT_SECONDS] * 3
    evidence = exc.evidence
    _assert_evidence_shape(evidence)
    assert evidence["navigation_status"] is None
    assert evidence["final_page_kind"] == "detail"
    assert evidence["show_request_failures"] == 0
    assert evidence["waited_seconds"] is not None
    assert evidence["waited_seconds"] < 2
    assert evidence["show_responses_unmatched"] == [expected]
    blob = json.dumps(evidence, ensure_ascii=False)
    assert "http" not in blob
    assert "UIDMARKER" not in blob
    assert "BODYMARKER" not in blob
    assert "QUERYMARKER" not in blob
    assert "COOKIE" not in blob


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code", [(401, LOGIN_REQUIRED), (403, LOGIN_REQUIRED), (429, RATE_LIMITED)])
async def test_show_blocking_status_stays_runtime_without_missing_evidence(monkeypatch, tmp_path, status, code):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan([{"url": SHOW_OTHER, "status": status, "json": {"ok": 0, "text_raw": "BODYMARKER"}}])
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert raised.value.runtime_blocking is True
    assert raised.value.code == code
    assert raised.value.code != DETAIL_SHOW_MISSING
    assert raised.value.attempts == 1
    assert raised.value.evidence == {}


@pytest.mark.asyncio
async def test_retry_keeps_only_the_last_attempt_evidence(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan(
        [{"url": SHOW_OTHER, "status": 404, "json": {"ok": 0}}],
        [{"url": SHOW_OTHER, "status": 404, "json": {"ok": 0}}],
        [{"url": SHOW_OTHER, "status": 400, "json": {"ok": 0, "text_raw": "BODYMARKER"}}],
    )
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    evidence = raised.value.evidence
    assert raised.value.code == DETAIL_SHOW_MISSING
    assert raised.value.attempts == 3
    assert evidence["show_responses_unmatched"] == [
        {"status": 400, "ok": 0, "id_matched": False, "body_error": ""},
    ]
    assert "BODYMARKER" not in json.dumps(evidence, ensure_ascii=False)


@pytest.mark.asyncio
async def test_unmatched_show_keeps_at_most_five_and_counts_request_failures(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    statuses = [400, 404, 410, 422, 451, 500]
    specs = [
        {"url": SHOW_OTHER, "failure": "net::ERR_FAILED"},
        *({"url": SHOW_OTHER, "status": status, "json": {"ok": 0}} for status in statuses),
    ]
    page.plan(specs)
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    evidence = raised.value.evidence
    assert raised.value.code == DETAIL_SHOW_MISSING
    assert evidence["show_request_failures"] == 1
    assert [item["status"] for item in evidence["show_responses_unmatched"]] == statuses[:5]
    assert len(evidence["show_responses_unmatched"]) == 5


@pytest.mark.asyncio
async def test_navigate_show_missing_records_navigation_status(monkeypatch, tmp_path):
    page, capture, context = _bind(monkeypatch, tmp_path)

    def new_page(url="about:blank", *, page=None):
        opened = _detail_load(FakeContext.new_page(context, url, page=page))
        opened.nav_status = 200
        opened.payloads = []
        return opened

    context.new_page = new_page
    pages = WeiboDetailPages(capture, page)
    with pytest.raises(WeiboDetailFetchError) as raised:
        await pages.open_by_navigate("https://weibo.com/88/525")
    evidence = raised.value.evidence
    assert raised.value.code == DETAIL_SHOW_MISSING
    assert raised.value.attempts == 1
    assert raised.value.retryable is True
    _assert_evidence_shape(evidence)
    assert evidence["navigation_status"] == 200
    assert evidence["final_page_kind"] == "detail"
    assert evidence["show_responses_unmatched"] == []
    assert evidence["show_request_failures"] == 0
    assert evidence["waited_seconds"] is not None


@pytest.mark.asyncio
async def test_navigate_unavailable_records_status_without_extra_wait(monkeypatch, tmp_path):
    page, capture, context = _bind(monkeypatch, tmp_path)
    waits: list[float] = []

    def new_page(url="about:blank", *, page=None):
        opened = _detail_load(FakeContext.new_page(context, url, page=page))
        opened.nav_status = 404
        original = capture.channel.wait_for

        async def wrapped(rule_name, *, after_seq, predicate, timeout):
            waits.append(timeout)
            return await original(rule_name, after_seq=after_seq, predicate=predicate, timeout=timeout)

        capture.channel.wait_for = wrapped
        return opened

    context.new_page = new_page
    pages = WeiboDetailPages(capture, page)
    with pytest.raises(WeiboDetailFetchError) as raised:
        await pages.open_by_navigate("https://weibo.com/88/525")
    assert raised.value.code == "detail_not_found"
    assert raised.value.retryable is False
    assert waits == []
    evidence = raised.value.evidence
    assert evidence["navigation_status"] == 404
    assert evidence["final_page_kind"] == "detail"
    assert evidence["waited_seconds"] is None
    assert evidence["show_responses_unmatched"] == []


@pytest.mark.asyncio
async def test_tab_not_opened_records_login_page_kind(monkeypatch, tmp_path):
    page, capture, context = _bind(monkeypatch, tmp_path)

    def new_page(url="about:blank", *, page=None):
        opened = _detail_load(FakeContext.new_page(context, url, page=page))

        async def goto(target, wait_until=None, timeout=None):
            opened.url = "https://passport.weibo.com/sso/signin?ticket=QUERYMARKER"
            raise PlaywrightTimeoutError("timeout")

        opened.goto = goto
        return opened

    context.new_page = new_page
    pages = WeiboDetailPages(capture, page)
    with pytest.raises(WeiboDetailFetchError) as raised:
        await pages.open_by_navigate("https://weibo.com/88/525")
    assert raised.value.code == DETAIL_TAB_NOT_OPENED
    assert raised.value.retryable is True
    evidence = raised.value.evidence
    assert evidence["navigation_status"] is None
    assert evidence["final_page_kind"] == "login"
    assert evidence["waited_seconds"] is None
    assert "QUERYMARKER" not in json.dumps(evidence, ensure_ascii=False)
    assert "http" not in json.dumps(evidence, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("detail_url", "kind"),
    [
        ("https://s.weibo.com/weibo?q=QUERYMARKER", "search"),
        ("https://weibo.com/404", "error_page"),
        ("https://weibo.com/u/UIDMARKER9F3C", "other"),
    ],
)
async def test_show_missing_page_kind_follows_final_address(monkeypatch, tmp_path, detail_url, kind):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.detail_url = detail_url
    page.plan([])
    pages = WeiboDetailPages(capture, page)

    async def dwell(detail_page, mid):
        if kind == "closed":
            detail_page.closed = True

    pages._dwell = dwell
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await pages.open_from_search(_candidate())
    finally:
        await capture.aclose()
    evidence = raised.value.evidence
    # #255：落到错误页记不可得（detail_not_found），其余仍是 detail_show_missing。
    expected = "detail_not_found" if kind == "error_page" else DETAIL_SHOW_MISSING
    assert raised.value.code == expected
    assert evidence["final_page_kind"] == kind
    assert evidence["navigation_status"] is None
    blob = json.dumps(evidence, ensure_ascii=False)
    assert "QUERYMARKER" not in blob
    assert "UIDMARKER" not in blob
    assert "http" not in blob


@pytest.mark.asyncio
async def test_show_missing_closed_page_kind(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan([])
    pages = WeiboDetailPages(capture, page)

    async def dwell(detail_page, mid):
        detail_page.closed = True

    pages._dwell = dwell
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await pages.open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert raised.value.code == DETAIL_SHOW_MISSING
    assert raised.value.evidence["final_page_kind"] == "closed"


@pytest.mark.asyncio
async def test_bad_identity_unavailable_evidence_is_empty_observation(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    pages = WeiboDetailPages(capture, page)
    with pytest.raises(WeiboDetailFetchError) as raised:
        await pages.open_by_navigate("https://example.test/not-weibo")
    assert raised.value.code == DETAIL_UNAVAILABLE
    assert raised.value.retryable is False
    assert raised.value.evidence == {
        "navigation_status": None,
        "final_page_kind": None,
        "show_responses_unmatched": [],
        "show_request_failures": 0,
        "show_response_pending": None,
        "waited_seconds": None,
    }


@pytest.mark.asyncio
async def test_pending_show_body_is_visible_in_evidence(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    pages = WeiboDetailPages(capture, page)
    pages._after_seq = capture.channel.ledger.last_seq
    monkeypatch.setattr(
        capture.channel, "latest_pending_seq", lambda _rule: capture.channel.ledger.last_seq + 1,
    )
    assert pages._attempt_evidence("525")["show_response_pending"] is True
    monkeypatch.setattr(capture.channel, "latest_pending_seq", lambda _rule: 0)
    assert pages._attempt_evidence("525")["show_response_pending"] is False
    await capture.aclose()


@pytest.mark.asyncio
async def test_faulted_channel_does_not_replace_the_candidate_failure(monkeypatch, tmp_path):
    from trippostcollect.runtime.page_capture import CaptureChannelError

    page, capture, _context = _bind(monkeypatch, tmp_path)
    pages = WeiboDetailPages(capture, page)
    pages._after_seq = 0

    def broken(*_args, **_kwargs):
        raise CaptureChannelError("faulted")

    monkeypatch.setattr(capture.channel, "drain", broken)
    error = pages._candidate("525", DETAIL_TAB_NOT_OPENED)
    assert error.code == DETAIL_TAB_NOT_OPENED
    assert error.runtime_blocking is False
    assert error.evidence["show_responses_unmatched"] == []
    assert error.evidence["show_response_pending"] is None
    await capture.aclose()


def _video_show() -> dict:
    payload = show_body(text="青岛栈桥")
    payload.pop("pic_infos", None)
    payload.pop("pic_ids", None)
    payload["page_info"] = {"object_type": "video"}
    return payload


@pytest.mark.asyncio
async def test_video_skip_is_not_a_candidate_failure(monkeypatch, tmp_path):
    from trippostcollect.application.collection import load_pagination_evidence

    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan([
        {"url": SHOW, "json": _video_show()},
        {"url": SIDE, "json": side_body()},
    ])
    crawler = make_crawler(settings(CRAWLER_MAX_SLEEP_SEC=0, ENABLE_GET_MEIDAS=False))
    crawler.context_page = page
    crawler._capture = capture
    crawler._opened_keyword = "青岛旅游"
    crawler.detail_pages = WeiboDetailPages(capture, page)
    try:
        await crawler.search()
    finally:
        await capture.aclose()
    assert _events(tmp_path, "candidate_skipped") == []
    stopped = _events(tmp_path, "adaptive_search_stopped")[-1]
    assert stopped["stop_reason"] == "source_exhausted"
    assert stopped["stop_detail"] == "single_page"
    assert stopped["valid_new_count"] == 0
    assert stopped["candidate_identities"] == ["525"]
    assert stopped["skipped_reason_counts"] == {"video": 1}
    evidence = load_pagination_evidence(tmp_path / "state.json")
    assert evidence["stop_reason"] == "source_exhausted"
    assert evidence["stop_event"]["skipped_reason_counts"] == {"video": 1}


def _countable_record(mid: str, *, images: bool) -> dict:
    record = {
        "note_id": mid,
        "content": "青岛栈桥",
        "author_platform_id": "88",
        "nickname": "海边",
        "followers_observed": True,
        "liked_count": 1,
        "comments_count": 2,
        "shared_count": 0,
        "content_detail_source": "desktop_detail",
    }
    if images:
        record["image_list"] = ["https://wx1.sinaimg.cn/large/a.jpg"]
    return record


@pytest.mark.asyncio
async def test_silent_skips_are_counted_without_changing_seen(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.dom["cards"] = [
        {"mid": "525", "uid": "88", "mblogid": "Abc12"},
        {"mid": "526", "uid": "88", "mblogid": "Abc13"},
        {"mid": "527", "uid": "88", "mblogid": "Abc14"},
        {"mid": "528", "uid": "88", "mblogid": "Abc15"},
        {"mid": "529", "uid": "88", "mblogid": "Abc16"},
    ]
    crawler = make_crawler(settings(CRAWLER_MAX_SLEEP_SEC=0, ENABLE_GET_MEIDAS=False))
    crawler.context_page = page
    crawler._capture = capture
    crawler._opened_keyword = "青岛旅游"
    crawler.detail_pages = WeiboDetailPages(capture, page)

    async def open_from_search(candidate):
        if candidate.mid == "525":
            return WeiboOpened(video=True)
        if candidate.mid == "526":
            return WeiboOpened()
        if candidate.mid == "527":
            return object()
        if candidate.mid == "528":
            return WeiboOpened(record=_countable_record("528", images=False))
        return WeiboOpened(record=_countable_record("529", images=True))

    async def get_note_images(record):
        raise WeiboImageDownloadError(record["note_id"], 0, "image_source_unavailable", 2)

    crawler.detail_pages.open_from_search = open_from_search
    crawler.get_note_images = get_note_images
    try:
        await crawler.search()
    finally:
        await capture.aclose()
    stopped = _events(tmp_path, "adaptive_search_stopped")[-1]
    assert stopped["stop_reason"] == "source_exhausted"
    assert stopped["valid_new_count"] == 0
    assert stopped["skipped_reason_counts"] == {
        "video": 1,
        "no_record": 2,
        "structural:missing_content_image": 1,
        "image:image_source_unavailable": 1,
    }
    assert stopped["candidate_identities"] == ["525", "528", "529"]
    skipped = _events(tmp_path, "candidate_skipped")
    assert [item["identity"] for item in skipped] == ["528", "529"]
    assert [item["error_code"] for item in skipped] == [
        "missing_content_image",
        "image_source_unavailable",
    ]


@pytest.mark.asyncio
async def test_repair_outcomes_cover_each_silent_skip(monkeypatch, tmp_path):
    from dataclasses import replace

    from trippostcollect.application.repair import load_weibo_repair_outcomes, post_repair_pagination_evidence
    from trippostcollect.artifacts.evidence import write_weibo_repair_outcomes

    page, capture, _context = _bind(monkeypatch, tmp_path)
    path = tmp_path / "weibo_repair_outcomes.json"
    crawler = make_crawler(settings(
        CRAWLER_TYPE="detail",
        SAVE_DATA_PATH=str(tmp_path),
        ENABLE_GET_MEIDAS=False,
        WEIBO_SPECIFIED_ID_LIST=tuple(
            f"https://weibo.com/88/{mid}"
            for mid in ("100", "200", "300", "301", "400", "500", "501", "600", "700")
        ),
    ))
    crawler.context_page = page
    crawler._capture = capture
    crawler.detail_pages = WeiboDetailPages(capture, page)
    stored: list[str] = []

    async def open_by_navigate(url: str):
        mid = url.rstrip("/").rsplit("/", 1)[-1]
        if mid == "100":
            raise WeiboDetailFetchError(
                mid, DETAIL_SHOW_MISSING, attempts=3, retryable=False,
                evidence={
                    "navigation_status": 404,
                    "final_page_kind": "detail",
                    "show_responses_unmatched": [
                        {"status": 404, "ok": 0, "id_matched": False, "body_error": ""},
                    ],
                    "show_request_failures": 0,
                    "waited_seconds": 15.0,
                    "request_url": "https://weibo.com/secret",
                },
            )
        if mid == "200":
            return WeiboOpened(video=True)
        if mid == "300":
            return WeiboOpened()
        if mid == "301":
            return object()
        if mid == "400":
            return WeiboOpened(record=_countable_record(mid, images=False))
        if mid == "700":
            raise WeiboDetailFetchError(mid, LOGIN_REQUIRED, runtime_blocking=True)
        return WeiboOpened(record=_countable_record(mid, images=True))

    async def get_note_images(record):
        if record["note_id"] == "500":
            raise WeiboImageDownloadError(record["note_id"], 0, "image_source_unavailable", 1)
        if record["note_id"] == "501":
            raise WeiboImageDownloadError(record["note_id"], 1, "image_download_retryable", 3)
        return None

    async def update_weibo_note(record):
        stored.append(record["note_id"])

    crawler.detail_pages.open_by_navigate = open_by_navigate
    crawler.get_note_images = get_note_images
    crawler.update_weibo_note = update_weibo_note
    crawler.ports = replace(
        crawler.ports,
        write_repair_outcomes=lambda outcomes: write_weibo_repair_outcomes(path, outcomes),
    )
    with pytest.raises(PlatformRuntimeError) as raised:
        await crawler.repair_specified()
    assert raised.value.code == LOGIN_REQUIRED
    assert stored == ["600"]
    text = path.read_text(encoding="utf-8")
    assert "http" not in text
    assert "weibo.com" not in text
    assert "secret" not in text
    loaded = load_weibo_repair_outcomes(path)
    by_id = {item["platform_post_id"]: item for item in loaded}
    assert set(by_id) == {"100", "200", "300", "301", "400", "500", "501"}
    assert by_id["100"]["error_code"] == DETAIL_SHOW_MISSING
    assert by_id["100"]["evidence_source"] == "weibo_detail"
    assert by_id["100"]["retryable"] is False
    assert by_id["100"]["attempts"] == 3
    assert by_id["100"]["evidence"]["navigation_status"] == 404
    assert by_id["100"]["evidence"]["final_page_kind"] == "detail"
    assert "request_url" not in by_id["100"]["evidence"]
    assert by_id["200"] == {
        "platform_post_id": "200",
        "error_code": "repair_target_video",
        "evidence_source": "weibo_video",
        "attempts": 1,
        "retryable": False,
    }
    assert by_id["300"]["error_code"] == "repair_target_no_record"
    assert by_id["300"]["evidence_source"] == "weibo_no_record"
    assert by_id["300"]["retryable"] is False
    assert by_id["301"]["error_code"] == "repair_target_no_record"
    assert by_id["301"]["evidence_source"] == "weibo_no_record"
    assert by_id["400"]["error_code"] == "missing_content_image"
    assert by_id["400"]["evidence_source"] == "weibo_structural"
    assert by_id["400"]["retryable"] is False
    assert by_id["500"]["error_code"] == "image_source_unavailable"
    assert by_id["500"]["evidence_source"] == "weibo_image"
    assert by_id["500"]["retryable"] is False
    assert by_id["500"]["attempts"] == 1
    assert by_id["501"]["error_code"] == "image_download_retryable"
    assert by_id["501"]["evidence_source"] == "weibo_image"
    assert by_id["501"]["retryable"] is True
    assert by_id["501"]["attempts"] == 3

    targets = [{"platform_post_id": mid} for mid in ("100", "200", "600", "800")]
    without = post_repair_pagination_evidence(
        targets, platform="weibo", successful_identities={"weibo:id:600"},
    )
    with_outcomes = post_repair_pagination_evidence(
        targets, platform="weibo", successful_identities={"weibo:id:600"},
        target_outcomes=loaded,
    )
    assert without["successful_candidate_count"] == with_outcomes["successful_candidate_count"] == 1
    assert without["skipped_candidate_count"] == with_outcomes["skipped_candidate_count"] == 3
    plain = {item["platform_post_id"]: item for item in without["skipped_candidate_failures"]}
    filled = {item["platform_post_id"]: item for item in with_outcomes["skipped_candidate_failures"]}
    assert set(plain) == set(filled) == {"100", "200", "800"}
    assert plain["100"]["error_code"] == "repair_target_no_valid_output"
    assert filled["800"]["error_code"] == "repair_target_no_valid_output"
    assert filled["800"]["evidence_source"] == "repair_target_output_difference"
    assert filled["100"]["error_code"] == DETAIL_SHOW_MISSING
    assert filled["100"]["evidence_source"] == "weibo_detail"
    assert filled["200"]["error_code"] == "repair_target_video"
    assert "http" not in json.dumps(filled, ensure_ascii=False)


@pytest.mark.asyncio
async def test_detail_dwell_is_drawn_from_two_to_three_seconds(monkeypatch, tmp_path):
    """详情停留抽样区间是 (2, 3)。点开前的搜索停顿仍是 (1.2, 2.8)，账本记下抽到的值。"""

    page, capture, _context = _bind(monkeypatch, tmp_path)
    draws: list[tuple[float, float]] = []

    def uniform(low, high):
        draws.append((float(low), float(high)))
        return float(low)

    monkeypatch.setattr(detail_mod.random, "uniform", uniform)
    page.plan([{"url": SHOW, "json": show_body()}, {"url": SIDE, "json": side_body()}])
    try:
        await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()

    pauses = [line for line in _visits(tmp_path) if line.get("kind") == "pause"]
    paired = [
        (line["stage"], bounds, line["seconds"])
        for line, bounds in zip(pauses, draws, strict=True)
    ]
    assert [bounds for stage, bounds, _seconds in paired if stage == "note_detail"] == [(2.0, 3.0)]
    assert [bounds for stage, bounds, _seconds in paired if stage == "search_results"] == [(1.2, 2.8)]
    assert [seconds for stage, _bounds, seconds in paired if stage == "note_detail"] == [2.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [SHOW, SHOW_MBLOGID])
async def test_ok0_show_is_unavailable_at_once_without_retry(monkeypatch, tmp_path, url):
    """#251：本帖的 show 返回 ok=0 时立即判不可得，不等满 15 秒，也不重开。"""

    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan([{"url": url, "status": 200, "json": {"ok": 0, "message": "BODYMARKER"}}])
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    exc = raised.value
    assert exc.code == detail_mod.DETAIL_SHOW_UNAVAILABLE
    assert exc.attempts == 1
    assert exc.retryable is False
    assert exc.runtime_blocking is False
    assert page.clicks == 1
    evidence = exc.evidence
    _assert_evidence_shape(evidence)
    assert evidence["final_page_kind"] == "detail"
    assert evidence["waited_seconds"] is not None
    assert evidence["waited_seconds"] < 2
    # 认领到的 ok=0 回复不算未命中（mblogid 认领也一样）。
    assert evidence["show_responses_unmatched"] == []
    assert "BODYMARKER" not in json.dumps(evidence, ensure_ascii=False)


@pytest.mark.asyncio
async def test_navigate_ok0_show_is_unavailable_at_once(monkeypatch, tmp_path):
    page, capture, context = _bind(monkeypatch, tmp_path)

    def new_page(url="about:blank", *, page=None):
        opened = _detail_load(FakeContext.new_page(context, url, page=page))
        opened.nav_status = 200
        opened.payloads = [{"url": SHOW, "status": 200, "json": {"ok": 0}}]
        return opened

    context.new_page = new_page
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await WeiboDetailPages(capture, page).open_by_navigate("https://weibo.com/88/525")
    finally:
        await capture.aclose()
    exc = raised.value
    assert exc.code == detail_mod.DETAIL_SHOW_UNAVAILABLE
    assert exc.attempts == 1
    assert exc.retryable is False
    assert exc.evidence["navigation_status"] == 200
    assert exc.evidence["waited_seconds"] < 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "spec",
    [
        {"url": SHOW, "status": 400, "json": {"ok": 0, "text_raw": "BODYMARKER"}},
        {"url": SHOW, "status": 404, "json": {"ok": 0}},
        {"url": SHOW, "status": 500, "json": {"ok": 0}},
        {"url": SHOW_MBLOGID, "status": 200, "json": {"ok": 1, "idstr": "999"}},
        {"url": SHOW, "status": 200, "body_error": json.JSONDecodeError("BODYMARKER", "doc", 0)},
    ],
)
async def test_claimed_error_show_fails_fast_and_lists_evidence(monkeypatch, tmp_path, spec):
    """#255：本帖的 show 回了错误形状时不等满 15 秒；照常重开，证据里列出该回复。"""

    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan([spec], [spec], [spec])
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    exc = raised.value
    assert exc.code == detail_mod.DETAIL_SHOW_ERROR
    assert exc.runtime_blocking is False
    assert exc.attempts == 3
    evidence = exc.evidence
    _assert_evidence_shape(evidence)
    assert evidence["waited_seconds"] < 2
    assert len(evidence["show_responses_unmatched"]) == 1
    assert "BODYMARKER" not in json.dumps(evidence, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400])
async def test_show_ok_minus_100_is_login_required(monkeypatch, tmp_path, status):
    """#255：本帖的 show 返回 ok=-100（未登录）判运行级登录失效，不逐条烧掉候选。"""

    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.plan([{"url": SHOW, "status": status, "json": {"ok": -100}}])
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert raised.value.runtime_blocking is True
    assert raised.value.code == LOGIN_REQUIRED
    assert raised.value.attempts == 1
    assert page.clicks == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("final_url", "code", "runtime"),
    [
        ("https://weibo.com/404", "detail_not_found", False),
        ("https://weibo.com/pagenotfound", "detail_not_found", False),
        ("https://passport.weibo.com/sso/signin", LOGIN_REQUIRED, True),
        ("https://weibo.com/88/525", DETAIL_SHOW_MISSING, False),
    ],
)
async def test_show_timeout_checks_final_page(monkeypatch, tmp_path, final_url, code, runtime):
    """#255：等满仍没有本帖 show 时，先看是否转去登录等阻断页，再看是否落到错误页。"""

    page, capture, context = _bind(monkeypatch, tmp_path)
    monkeypatch.setattr(detail_mod, "DETAIL_RESPONSE_TIMEOUT_SECONDS", 0.05)

    def new_page(url="about:blank", *, page=None):
        opened = _detail_load(FakeContext.new_page(context, url, page=page))
        opened.nav_status = 200
        opened.payloads = []

        async def late_goto(target, **kwargs):
            opened.url = final_url
            return type("R", (), {"status": 200})()

        opened.goto = late_goto
        return opened

    context.new_page = new_page
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await WeiboDetailPages(capture, page).open_by_navigate("https://weibo.com/88/525")
    finally:
        await capture.aclose()
    assert raised.value.code == code
    assert raised.value.runtime_blocking is runtime


@pytest.mark.asyncio
async def test_show_without_author_id_is_not_retried(monkeypatch, tmp_path):
    """#256：本帖 show 没有作者 ID 时重开也一样，只打开 1 次。"""

    page, capture, _context = _bind(monkeypatch, tmp_path)
    body = show_body()
    body["user"] = {}
    page.plan([{"url": SHOW, "json": body}])
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert raised.value.code == "author_profile_missing"
    assert raised.value.retryable is False
    assert page.clicks == 1


@pytest.mark.asyncio
async def test_side_user_error_fails_fast(monkeypatch, tmp_path):
    """#256：本作者的 sideUser 回了错误形状时不等满 15 秒。"""

    page, capture, _context = _bind(monkeypatch, tmp_path)
    waits: list[float] = []
    original = capture.channel.wait_for

    async def timed(rule_name, *, after_seq, predicate, timeout):
        started = asyncio.get_running_loop().time()
        try:
            return await original(rule_name, after_seq=after_seq, predicate=predicate, timeout=timeout)
        finally:
            waits.append(asyncio.get_running_loop().time() - started)

    capture.channel.wait_for = timed
    spec = [{"url": SHOW, "json": show_body()}, {"url": SIDE, "status": 200, "json": {"ok": 0}}]
    page.plan(spec, spec, spec)
    try:
        with pytest.raises(WeiboDetailFetchError) as raised:
            await WeiboDetailPages(capture, page).open_from_search(_candidate())
    finally:
        await capture.aclose()
    assert raised.value.code == "author_profile_missing"
    assert max(waits) < 2


def _openable_cards(page: SearchPage) -> None:
    """两张卡片都能点开。纯视频若被送进详情，账本上会留下 click_card。"""

    def locator(selector: str) -> Locator:
        item = Locator(page, selector)

        async def count():
            if "div.from a" in selector and "[mid=" in selector:
                return 1
            return 0

        async def get_attribute(name: str):
            if name != "href":
                return None
            if 'mid="526"' in selector:
                return "//weibo.com/89/Vid01"
            return "//weibo.com/88/Abc12"

        async def click(timeout=None):
            page.clicks += 1
            detail = page.context.new_page(page.detail_url)
            detail.payloads = list(page.payloads_for(page.clicks))
            page.opened = detail

        item.count = count
        item.get_attribute = get_attribute
        item.click = click
        item.nth = lambda index: item
        return item

    page.locator = locator


@pytest.mark.asyncio
async def test_video_card_does_not_open_detail_while_image_card_does(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.dom = {
        "cards": [
            {"mid": "525", "uid": "88", "mblogid": "Abc12"},
            {"mid": "526", "uid": "89", "mblogid": "Vid01", "video_only": True},
        ],
        "has_pager": False,
        "current_text": "",
        "page_info": "",
        "next_disabled": None,
        "max_page": None,
        "no_results": False,
    }
    _openable_cards(page)
    page.plan([
        {"url": SHOW, "json": show_body()},
        {"url": SIDE, "json": side_body()},
    ])
    crawler = make_crawler(settings(
        CRAWLER_MAX_SLEEP_SEC=0,
        ENABLE_GET_MEIDAS=False,
        SAVE_DATA_PATH=str(tmp_path),
    ))
    crawler.context_page = page
    crawler._capture = capture
    crawler._opened_keyword = "青岛旅游"
    pages = WeiboDetailPages(capture, page)
    opened_mids: list[str] = []
    real_open = pages.open_from_search

    async def open_from_search(candidate):
        opened_mids.append(candidate.mid)
        return await real_open(candidate)

    pages.open_from_search = open_from_search
    crawler.detail_pages = pages
    try:
        await crawler.search()
    finally:
        await capture.aclose()

    assert opened_mids == ["525"]
    assert page.clicks == 1
    stopped = _events(tmp_path, "adaptive_search_stopped")[-1]
    assert stopped["stop_reason"] == "source_exhausted"
    assert stopped["stop_detail"] == "single_page"
    assert stopped["batch_complete"] is True
    assert stopped["valid_new_count"] == 1
    assert stopped["candidate_identities"] == ["525", "526"]
    assert stopped["skipped_reason_counts"] == {"video_card": 1}
    assert _events(tmp_path, "candidate_skipped") == []
    rows = _visits(tmp_path)
    visits = [item for item in rows if item.get("kind") == "visit"]
    assert [item.get("subject_id") for item in visits if item.get("stage") == "note_detail"] == ["525"]
    assert [item.get("subject_id") for item in visits if item.get("stage") == "creator_profile"] == ["88"]
    click_targets = [
        item.get("target", {}).get("note_id")
        for item in rows
        if item.get("kind") == "action" and item.get("action") == "click_card"
    ]
    assert click_targets == ["525"]
    search_items = [
        item.get("items") for item in visits if item.get("stage") == "search_results"
    ]
    assert search_items[-1] == [{"id": "525"}, {"id": "526"}]


@pytest.mark.asyncio
async def test_repair_does_not_read_search_card_video_flag(monkeypatch, tmp_path):
    page, capture, _context = _bind(monkeypatch, tmp_path)
    page.dom["cards"] = [{
        "mid": "525", "uid": "88", "mblogid": "Abc12", "video_only": True,
    }]
    script_reads: list[str] = []
    original_evaluate = page.evaluate

    async def evaluate(script, arg=None):
        if "feed_list_item" in script:
            script_reads.append("search_cards")
        return await original_evaluate(script, arg)

    page.evaluate = evaluate
    crawler = make_crawler(settings(
        CRAWLER_TYPE="detail",
        SAVE_DATA_PATH=str(tmp_path),
        ENABLE_GET_MEIDAS=False,
        WEIBO_SPECIFIED_ID_LIST=("https://weibo.com/88/525",),
    ))
    crawler.context_page = page
    crawler._capture = capture
    crawler.detail_pages = WeiboDetailPages(capture, page)
    navigated: list[str] = []

    async def open_by_navigate(url: str):
        navigated.append(url)
        return WeiboOpened(record=_countable_record("525", images=True))

    stored: list[str] = []

    async def update_weibo_note(record):
        stored.append(record["note_id"])

    crawler.detail_pages.open_by_navigate = open_by_navigate
    crawler.update_weibo_note = update_weibo_note
    try:
        await crawler.repair_specified()
    finally:
        await capture.aclose()
    assert navigated == ["https://weibo.com/88/525"]
    assert stored == ["525"]
    assert script_reads == []
    assert crawler._repair_outcomes == []
