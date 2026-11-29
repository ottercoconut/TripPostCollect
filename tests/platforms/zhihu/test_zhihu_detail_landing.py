"""#254 知乎准入以外的打开落到 404 页或首页：不可得，只打开一次。不访问平台、不启动浏览器。"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from trippostcollect.application.repair import (
    ZHIHU_LANDING_UNAVAILABLE_CODES as REPAIR_LANDING_CODES,
    post_repair_pagination_evidence,
)
from trippostcollect.platforms.zhihu.detail_page import classify_admit_landing, classify_detail_landing
from trippostcollect.platforms.zhihu.models import (
    ADMIT_NOT_FOUND,
    ADMIT_REDIRECT_HOME,
    DETAIL_NOT_FOUND,
    DETAIL_REDIRECT_HOME,
    ZHIHU_LANDING_UNAVAILABLE_CODES,
    PlatformRuntimeError,
    ZhihuContent,
)

from .support import END, search_page
from .test_zhihu_detail_page import ledger_lines, prepare


ANSWER = "https://www.zhihu.com/question/10/answer/101"
ARTICLE = "https://zhuanlan.zhihu.com/p/202"
NOT_FOUND_PAGE = "https://www.zhihu.com/404"
HOME = "https://www.zhihu.com/"


def test_landing_code_sets_agree_without_the_app_importing_zhihu() -> None:
    assert REPAIR_LANDING_CODES == ZHIHU_LANDING_UNAVAILABLE_CODES == {DETAIL_NOT_FOUND, DETAIL_REDIRECT_HOME}


def test_classify_detail_landing_only_names_404_and_home() -> None:
    assert classify_detail_landing(ANSWER, 404) == DETAIL_NOT_FOUND
    assert classify_detail_landing(NOT_FOUND_PAGE, 200) == DETAIL_NOT_FOUND
    assert classify_detail_landing(NOT_FOUND_PAGE, None) == DETAIL_NOT_FOUND
    assert classify_detail_landing(HOME, 200) == DETAIL_REDIRECT_HOME
    assert classify_detail_landing("https://zhihu.com", None) == DETAIL_REDIRECT_HOME
    # 其他形状按原逻辑继续读页面状态。
    assert classify_detail_landing(ANSWER, 200) == ""
    assert classify_detail_landing(ARTICLE, 200) == ""
    assert classify_detail_landing("https://www.zhihu.com/question/10", None) == ""
    assert classify_detail_landing("https://www.zhihu.com/4040", 200) == ""
    assert classify_detail_landing("https://zhuanlan.zhihu.com/", None) == ""
    # 准入的既有码不变。
    assert classify_admit_landing(NOT_FOUND_PAGE, "101", 200)[1] == ADMIT_NOT_FOUND
    assert classify_admit_landing(ANSWER, "101", 404)[1] == ADMIT_NOT_FOUND
    assert classify_admit_landing(HOME, "101", 200)[1] == ADMIT_REDIRECT_HOME


def _navigates(root) -> int:
    return sum(
        1 for line in ledger_lines(root) if line["kind"] == "action" and line["action"] == "navigate"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "rule", "code"),
    [
        (ANSWER, {"url": ANSWER, "status": 404}, DETAIL_NOT_FOUND),
        (ANSWER, {"url": NOT_FOUND_PAGE, "status": 200}, DETAIL_NOT_FOUND),
        (ANSWER, {"url": HOME, "status": 200}, DETAIL_REDIRECT_HOME),
        (ARTICLE, {"url": ARTICLE, "status": 404}, DETAIL_NOT_FOUND),
        (ARTICLE, {"url": NOT_FOUND_PAGE, "status": 200}, DETAIL_NOT_FOUND),
        (ARTICLE, {"url": HOME, "status": 200}, DETAIL_REDIRECT_HOME),
    ],
)
async def test_direct_repair_landing_is_unavailable_after_one_open(monkeypatch, tmp_path, url, rule, code):
    crawler, _page, root = prepare(monkeypatch, tmp_path)
    crawler.browser_context.redirects[url] = rule

    result = await crawler.get_note_detail(url, asyncio.Semaphore(1))

    assert result is None
    opened = [page for page in crawler.browser_context.pages if page.requested_urls]
    assert [page.requested_urls for page in opened] == [[url]]
    assert _navigates(root) == 1
    assert crawler._repair_outcomes == [{
        "platform_post_id": url.rsplit("/", 1)[-1],
        "error_code": code,
        "evidence_source": "zhihu_detail",
        "attempts": 1,
        "retryable": False,
    }]
    actions = [line["action"] for line in ledger_lines(root) if line["kind"] == "action"]
    assert "click_author" not in actions
    assert not [line for line in ledger_lines(root) if line["kind"] == "visit" and line["stage"] == "note_detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rule", "code"),
    [
        ({"url": HOME, "status": 200, "markers": {".signFlowModal": True}}, "login_required"),
        ({"url": HOME, "status": 200, "markers": {"text=安全验证": True}}, "captcha_detected"),
        ({"url": NOT_FOUND_PAGE, "status": 200, "markers": {"text=拖动滑块": True}}, "captcha_detected"),
        ({"url": ANSWER, "status": 404, "markers": {"text=密码登录": True}}, "login_required"),
        ({"url": "https://www.zhihu.com/signin?next=%2F", "status": 404}, "login_required"),
        ({"url": "https://www.zhihu.com/account/unhuman", "status": 200}, "captcha_detected"),
    ],
)
async def test_runtime_blocking_wins_over_direct_landing(monkeypatch, tmp_path, rule, code):
    crawler, _page, root = prepare(monkeypatch, tmp_path)
    crawler.browser_context.redirects[ANSWER] = rule

    with pytest.raises(PlatformRuntimeError) as raised:
        await crawler.get_note_detail(ANSWER, asyncio.Semaphore(1))

    assert raised.value.code == code
    assert crawler._repair_outcomes == []
    assert _navigates(root) == 1


@pytest.mark.asyncio
async def test_other_direct_shapes_keep_the_old_retries(monkeypatch, tmp_path):
    crawler, _page, root = prepare(monkeypatch, tmp_path)
    crawler.browser_context.redirects[ANSWER] = {"url": "https://www.zhihu.com/question/10", "status": 200}

    result = await crawler.get_note_detail(ANSWER, asyncio.Semaphore(1))

    assert result is not None
    assert result.content_detail_status == "parse_failed"
    assert crawler._repair_outcomes == []
    assert _navigates(root) == 3


def _card(**extra) -> dict:
    return {"id": "101", "type": "answer", "href": ANSWER, **extra}


def _events(root) -> list[dict]:
    return json.loads((root / "state.json").read_text(encoding="utf-8"))["events"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("landing", "code"),
    [(NOT_FOUND_PAGE, DETAIL_NOT_FOUND), (HOME, DETAIL_REDIRECT_HOME)],
)
async def test_click_landing_is_one_skipped_candidate_in_seen(monkeypatch, tmp_path, landing, code):
    crawler, page, root = prepare(monkeypatch, tmp_path)
    page.cards = [_card(landing=landing)]
    page.state_for = lambda _card: ""  # 404 页与首页没有目标实体
    content = ZhihuContent(content_id="101", question_id="10", content_type="answer", content_text="摘要")
    crawler._next_search_page = AsyncMock(side_effect=[search_page([content]), END])
    store = AsyncMock()
    monkeypatch.setattr(crawler, "_store_content", store)

    await crawler.search()

    store.assert_not_awaited()
    assert page.clicks == ["101"]
    events = _events(root)
    skipped = [event["details"] for event in events if event["type"] == "candidate_skipped"]
    assert len(skipped) == 1
    assert skipped[0]["identity"] == "101"
    assert skipped[0]["error_code"] == code
    assert skipped[0]["attempts"] == 1
    assert skipped[0]["retryable"] is False
    stopped = [event for event in events if event["type"] == "adaptive_search_stopped"][-1]
    assert stopped["details"]["stop_reason"] == "source_exhausted"
    assert "101" in stopped["details"]["candidate_identities"]
    actions = [line["action"] for line in ledger_lines(root) if line["kind"] == "action"]
    assert actions.count("click_card") == 1
    assert "click_author" not in actions


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("landing", "markers", "code"),
    [
        (HOME, {".signFlowModal": True}, "login_required"),
        (NOT_FOUND_PAGE, {"text=人机验证": True}, "captcha_detected"),
    ],
)
async def test_runtime_blocking_wins_over_click_landing(monkeypatch, tmp_path, landing, markers, code):
    crawler, page, root = prepare(monkeypatch, tmp_path)
    page.cards = [_card(landing=landing, markers=markers)]
    content = ZhihuContent(content_id="101", question_id="10", content_type="answer")
    crawler._next_search_page = AsyncMock(side_effect=[search_page([content]), END])

    await crawler.search()

    events = _events(root)
    assert not [event for event in events if event["type"] == "candidate_skipped"]
    stopped = [event for event in events if event["type"] == "adaptive_search_stopped"][-1]
    assert stopped["details"]["stop_reason"] == "runtime_failed"
    assert stopped["details"]["stop_detail"] == code
    assert "101" not in stopped["details"]["candidate_identities"]


@pytest.mark.asyncio
async def test_search_page_blocking_wins_over_click_landing(monkeypatch, tmp_path):
    crawler, page, root = prepare(monkeypatch, tmp_path)
    page.cards = [_card(landing=NOT_FOUND_PAGE)]
    page.markers = {"text=安全验证": True}
    content = ZhihuContent(content_id="101", question_id="10", content_type="answer")
    crawler._next_search_page = AsyncMock(side_effect=[search_page([content]), END])

    await crawler.search()

    events = _events(root)
    assert not [event for event in events if event["type"] == "candidate_skipped"]
    stopped = [event for event in events if event["type"] == "adaptive_search_stopped"][-1]
    assert stopped["details"]["stop_detail"] == "captcha_detected"


def test_repair_evidence_lists_landing_codes_unavailable_only_for_zhihu() -> None:
    outcome = {
        "platform_post_id": "102",
        "error_code": DETAIL_NOT_FOUND,
        "evidence_source": "zhihu_detail",
        "attempts": 1,
        "retryable": False,
    }
    zhihu = post_repair_pagination_evidence(
        [{"platform_post_id": "101"}, {"platform_post_id": "102"}],
        platform="zhihu",
        successful_identities={"zhihu:id:101"},
        target_outcomes=[outcome],
    )
    assert zhihu["skipped_candidate_count"] == 0
    assert zhihu["unavailable_candidate_ids"] == ["102"]
    other = post_repair_pagination_evidence(
        [{"platform_post_id": "102"}],
        platform="douyin",
        successful_identities=set(),
        target_outcomes=[outcome],
    )
    assert other["skipped_candidate_count"] == 1
    assert "unavailable_candidate_ids" not in other
