"""#256 知乎匿名作者：详情状态已能判定时不重开。不访问平台、不启动浏览器。"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from trippostcollect.application.repair import (
    CONTENT_UNAVAILABLE_CODES_BY_PLATFORM,
    post_repair_pagination_evidence,
)
from trippostcollect.platforms.zhihu.detail_page import author_state_is_anonymous
from trippostcollect.platforms.zhihu.models import (
    AUTHOR_ANONYMOUS,
    AUTHOR_FIELD_UNSATISFIED_CODES,
    DETAIL_NO_RETRY_CODES,
    ZHIHU_UNAVAILABLE_CODES,
    ZhihuContent,
    ZhihuDetailFetchError,
)
from trippostcollect.platforms.zhihu.parser import ZhihuExtractor

from .support import END, search_page
from .test_zhihu_detail_page import ledger_lines, prepare


ANSWER = "https://www.zhihu.com/question/10/answer/101"
ARTICLE = "https://zhuanlan.zhihu.com/p/202"
ADMIT = "https://www.zhihu.com/answer/101"
CANONICAL = "https://www.zhihu.com/question/10/answer/101"


def _quiet(monkeypatch) -> None:
    import trippostcollect.platforms.zhihu.detail_page as detail_page

    monkeypatch.setattr(detail_page, "DETAIL_DWELL_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(detail_page, "DETAIL_RETRY_PAUSE_SECONDS", 0)
    monkeypatch.setattr(detail_page, "DETAIL_OPEN_MIN_INTERVAL_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(detail_page, "AUTHOR_CLICK_PAUSE_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(detail_page, "AUTHOR_TAB_HOLD_SECONDS", (0.0, 0.0))


def _answer_state(content_id: str, author: dict) -> str:
    entity = {
        "id": content_id,
        "type": "answer",
        "content": "<p>匿名正文</p>",
        "createdTime": 1_700_000_000,
        "updatedTime": 1_700_000_100,
        "question": {"id": "10"},
        "author": author,
    }
    return json.dumps({"initialState": {"entities": {"answers": {content_id: entity}}}})


def _article_state(content_id: str, author: dict) -> str:
    entity = {
        "id": content_id,
        "type": "article",
        "content": "<p>匿名专栏</p>",
        "createdTime": 1_700_000_000,
        "title": "青岛",
        "author": author,
    }
    return json.dumps({"initialState": {"entities": {"articles": {content_id: entity}}}})


def _card() -> dict:
    return {"id": "101", "type": "answer", "href": ANSWER}


def _events(root) -> list[dict]:
    return json.loads((root / "state.json").read_text(encoding="utf-8"))["events"]


def _actions(root) -> list[str]:
    return [line["action"] for line in ledger_lines(root) if line["kind"] == "action"]


@pytest.mark.parametrize(
    ("author", "platform_id", "nickname"),
    [
        ({"id": "0", "name": "匿名用户", "url_token": "", "urlToken": ""}, "0", "匿名用户"),
        ({"id": "anonymous", "name": "匿名用户", "url_token": ""}, "anonymous", "匿名用户"),
        # 整数 0 在解析器里是假值，id 和昵称都留不下来，只剩空 token。
        ({"id": 0, "name": "匿名用户", "url_token": "", "urlToken": ""}, "", ""),
        ({"id": "member-1", "name": "青岛作者", "url_token": ""}, "member-1", "青岛作者"),
    ],
)
def test_parser_keeps_the_fields_used_to_recognize_an_anonymous_author(
    author, platform_id, nickname,
) -> None:
    content, code = ZhihuExtractor().content_from_initial_data(
        _answer_state("101", author), "101", "answer",
    )
    assert code == ""
    assert content is not None
    assert content.creator_url_token == ""
    assert content.author_platform_id == platform_id
    assert content.user_nickname == nickname
    assert author_state_is_anonymous(content) is True


def test_anonymous_code_is_not_retryable_and_not_unavailable() -> None:
    assert AUTHOR_ANONYMOUS in AUTHOR_FIELD_UNSATISFIED_CODES
    assert AUTHOR_ANONYMOUS in DETAIL_NO_RETRY_CODES
    assert AUTHOR_ANONYMOUS not in ZHIHU_UNAVAILABLE_CODES
    assert AUTHOR_ANONYMOUS not in CONTENT_UNAVAILABLE_CODES_BY_PLATFORM["zhihu"]
    named = ZhihuContent(creator_url_token="qingdao", author_platform_id="0", user_nickname="匿名用户")
    assert author_state_is_anonymous(named) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "author",
    [
        {"id": "0", "name": "匿名用户", "url_token": "", "urlToken": ""},
        {"id": 0, "name": "匿名用户", "url_token": ""},
        {"id": "anonymous", "name": "匿名用户", "urlToken": ""},
    ],
)
async def test_search_detail_does_not_reopen_an_anonymous_author(monkeypatch, tmp_path, author):
    _quiet(monkeypatch)
    crawler, page, root = prepare(monkeypatch, tmp_path)
    page.cards = [_card()]
    page.state_for = lambda _card: _answer_state("101", author)
    content = ZhihuContent(content_id="101", question_id="10", content_type="answer")

    with pytest.raises(ZhihuDetailFetchError) as caught:
        await crawler.enrich_search_content_detail(content)

    assert caught.value.code == AUTHOR_ANONYMOUS
    assert caught.value.attempts == 1
    assert caught.value.runtime_blocking is False
    assert page.clicks == ["101"]
    assert _actions(root).count("click_card") == 1
    assert "click_author" not in _actions(root)


@pytest.mark.asyncio
async def test_anonymous_author_is_one_non_retryable_seen_candidate(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    crawler, page, root = prepare(monkeypatch, tmp_path)
    page.cards = [_card()]
    page.state_for = lambda _card: _answer_state(
        "101", {"id": "0", "name": "匿名用户", "url_token": ""},
    )
    content = ZhihuContent(
        content_id="101", question_id="10", content_type="answer", content_text="摘要",
    )
    crawler._next_search_page = AsyncMock(side_effect=[search_page([content]), END])
    store = AsyncMock()
    monkeypatch.setattr(crawler, "_store_content", store)

    await crawler.search()

    store.assert_not_awaited()
    events = _events(root)
    skipped = [event["details"] for event in events if event["type"] == "candidate_skipped"]
    assert len(skipped) == 1
    assert skipped[0]["identity"] == "101"
    assert skipped[0]["error_code"] == AUTHOR_ANONYMOUS
    assert skipped[0]["attempts"] == 1
    assert skipped[0]["retryable"] is False
    stopped = [event for event in events if event["type"] == "adaptive_search_stopped"][-1]
    assert stopped["details"]["stop_reason"] == "source_exhausted"
    assert stopped["details"]["valid_new_count"] == 0
    assert "101" in stopped["details"]["candidate_identities"]
    assert page.clicks == ["101"]


@pytest.mark.asyncio
async def test_direct_repair_anonymous_author_is_not_unavailable(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    crawler, _page, root = prepare(monkeypatch, tmp_path)
    crawler.browser_context.redirects[ANSWER] = {
        "url": ANSWER,
        "status": 200,
        "state": _answer_state("101", {"id": "0", "name": "匿名用户", "url_token": ""}),
    }

    result = await crawler.get_note_detail(ANSWER, asyncio.Semaphore(1))

    assert result is not None
    assert result.content_detail_status == "request_failed"
    assert _actions(root).count("navigate") == 1
    assert "click_author" not in _actions(root)
    assert crawler._repair_outcomes == [{
        "platform_post_id": "101",
        "error_code": AUTHOR_ANONYMOUS,
        "evidence_source": "zhihu_detail",
        "attempts": 1,
        "retryable": False,
    }]
    evidence = post_repair_pagination_evidence(
        [{"platform_post_id": "101"}],
        platform="zhihu",
        successful_identities=set(),
        target_outcomes=crawler._repair_outcomes,
    )
    assert "unavailable_candidate_ids" not in evidence
    assert evidence["skipped_candidate_failures"][0]["error_code"] == AUTHOR_ANONYMOUS
    assert evidence["skipped_candidate_failures"][0]["retryable"] is False


@pytest.mark.asyncio
async def test_admit_chain_anonymous_author_opens_once(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    crawler, _page, root = prepare(monkeypatch, tmp_path)
    crawler.browser_context.redirects[ADMIT] = {
        "url": CANONICAL,
        "status": 200,
        "state": _answer_state("101", {"id": "0", "name": "匿名用户", "url_token": ""}),
    }

    result = await crawler.get_note_detail(ADMIT, asyncio.Semaphore(1))

    assert result is not None
    assert result.content_detail_status == "request_failed"
    assert _actions(root).count("navigate") == 1
    assert crawler._repair_outcomes[0]["error_code"] == AUTHOR_ANONYMOUS
    assert crawler._repair_outcomes[0]["retryable"] is False


@pytest.mark.asyncio
async def test_article_repair_anonymous_author_opens_once(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    crawler, _page, root = prepare(monkeypatch, tmp_path)
    crawler.browser_context.redirects[ARTICLE] = {
        "url": ARTICLE,
        "status": 200,
        "state": _article_state("202", {"id": "0", "name": "匿名用户", "url_token": ""}),
    }

    await crawler.get_note_detail(ARTICLE, asyncio.Semaphore(1))

    assert _actions(root).count("navigate") == 1
    assert crawler._repair_outcomes[0]["platform_post_id"] == "202"
    assert crawler._repair_outcomes[0]["error_code"] == AUTHOR_ANONYMOUS


@pytest.mark.asyncio
async def test_legal_token_without_author_link_still_retries(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    crawler, page, root = prepare(monkeypatch, tmp_path)
    page.author_block = "no-author"
    page.cards = [_card()]
    content = ZhihuContent(content_id="101", question_id="10", content_type="answer")

    with pytest.raises(ZhihuDetailFetchError) as caught:
        await crawler.enrich_search_content_detail(content)

    assert caught.value.code == "author_link_missing"
    assert caught.value.attempts == 3
    assert page.clicks == ["101", "101", "101"]
    assert _actions(root).count("click_card") == 3


@pytest.mark.asyncio
async def test_illegal_token_that_is_not_anonymous_still_retries(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    crawler, page, _root = prepare(monkeypatch, tmp_path)
    page.cards = [_card()]
    page.state_for = lambda _card: _answer_state(
        "101", {"id": "member-1", "name": "青岛作者", "url_token": "not a token"},
    )
    content = ZhihuContent(content_id="101", question_id="10", content_type="answer")

    with pytest.raises(ZhihuDetailFetchError) as caught:
        await crawler.enrich_search_content_detail(content)

    assert caught.value.code == "author_link_missing"
    assert caught.value.attempts == 3
    assert page.clicks == ["101", "101", "101"]


@pytest.mark.asyncio
async def test_login_page_is_not_recorded_as_anonymous(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    crawler, page, root = prepare(monkeypatch, tmp_path)
    page.cards = [{
        "id": "101", "type": "answer", "href": ANSWER,
        "landing": "https://www.zhihu.com/signin",
    }]
    page.state_for = lambda _card: _answer_state(
        "101", {"id": "0", "name": "匿名用户", "url_token": ""},
    )
    content = ZhihuContent(content_id="101", question_id="10", content_type="answer")
    crawler._next_search_page = AsyncMock(side_effect=[search_page([content]), END])

    await crawler.search()

    events = _events(root)
    assert not [event for event in events if event["type"] == "candidate_skipped"]
    stopped = [event for event in events if event["type"] == "adaptive_search_stopped"][-1]
    assert stopped["details"]["stop_reason"] == "runtime_failed"
    assert stopped["details"]["stop_detail"] == "login_required"
    assert "101" not in stopped["details"]["candidate_identities"]
