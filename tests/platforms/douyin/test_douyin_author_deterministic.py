"""#256 抖音作者：缺身份不开浮层，资料错误答复立即失败。不访问平台、不启动浏览器。"""

from __future__ import annotations

import json
import time

import pytest

from trippostcollect.application.repair import CONTENT_UNAVAILABLE_CODES_BY_PLATFORM
from trippostcollect.application.visit_gate import validate_content_visits
from trippostcollect.platforms.douyin.detail_page import (
    AUTHOR_DETERMINISTIC_CODES,
    AUTHOR_IDENTITY_MISSING,
    AUTHOR_PROFILE_ERROR,
    AUTHOR_PROFILE_ERROR_REPEATED,
    AUTHOR_PROFILE_ERROR_RUNTIME_STREAK,
    DouyinDetailFetchError,
    profile_error_evidence,
    profile_targets_author,
)
from trippostcollect.platforms.douyin.search_page import DOUYIN_USER_PROFILE_RULE
from trippostcollect.runtime.page_capture import CapturedResponse

from .test_douyin_l1 import (
    AWEME,
    ROUND_KEYWORD,
    SEC,
    UID,
    _arm_author,
    _events,
    _prepare_round,
    _round_page,
    harness,
    image_aweme,
    lines_of,
    profile_user,
)
from trippostcollect.platforms.douyin import detail_page


SECRET = "封禁口令-青鸟"
LEAK = "SHOULD-NOT-LEAK"
OTHER = "MS4wLjABAAAAother"


def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(detail_page, "DETAIL_DWELL_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(detail_page, "AUTHOR_CLICK_PAUSE_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(detail_page, "AUTHOR_TAB_HOLD_SECONDS", (0.0, 0.0))
    monkeypatch.setattr(detail_page, "DETAIL_RETRY_PAUSE_SECONDS", 0)


def _profile_url(sec_uid: str, *, extra: str = "") -> str:
    query = f"sec_user_id={sec_uid}"
    if extra:
        query = f"{query}&trace={extra}"
    return f"https://www.douyin.com/aweme/v1/web/user/profile/other/?{query}"


def _captured(payload: dict, url: str = "", *, status: int = 200) -> CapturedResponse:
    return CapturedResponse(
        rule=DOUYIN_USER_PROFILE_RULE,
        seq=1,
        page_role="author",
        route="user",
        query_keys=(),
        endpoint="GET www.douyin.com /aweme/v1/web/user/profile/other/",
        status=status,
        verify_headers_present=False,
        request_json=None,
        json=payload,
        observed_at="2026-11-20T00:00:00+00:00",
        request_url=url,
    )


def _jsonl_records(tmp_path) -> list[dict]:
    records = []
    for path in (tmp_path / "out").rglob("*.jsonl"):
        if path.name == "image_manifest.jsonl":
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def test_new_author_codes_are_not_unavailable() -> None:
    unavailable = CONTENT_UNAVAILABLE_CODES_BY_PLATFORM["douyin"]
    assert AUTHOR_IDENTITY_MISSING in AUTHOR_DETERMINISTIC_CODES
    assert AUTHOR_PROFILE_ERROR in AUTHOR_DETERMINISTIC_CODES
    assert not AUTHOR_DETERMINISTIC_CODES & unavailable


def test_profile_subject_prefers_response_then_request_then_unknown() -> None:
    matched = _captured(
        {"status_code": 8, "user": {"sec_uid": SEC, "uid": UID}},
        _profile_url("someone-else"),
    )
    assert profile_targets_author(matched, sec_uid=SEC, uid=UID) is True
    other = _captured({"status_code": 8}, _profile_url(OTHER))
    assert profile_targets_author(other, sec_uid=SEC, uid=UID) is False
    unknown = _captured({"status_code": 8}, "https://www.douyin.com/aweme/v1/web/user/profile/other/")
    assert profile_targets_author(unknown, sec_uid=SEC, uid=UID) is None
    evidence = profile_error_evidence({"status_code": "2099", "status_msg": SECRET, "user": {"uid": UID}})
    assert evidence == {"status_code": 2099, "status_msg_present": True}
    assert SECRET not in json.dumps(evidence)
    assert UID not in json.dumps(evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["sec_uid", "uid"])
async def test_missing_author_identity_does_not_open_the_modal(tmp_path, field):
    _capture, pages, page = harness(tmp_path)
    _arm_author(page)
    aweme = image_aweme()
    aweme["author"][field] = ""
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_from_search(aweme)
    assert raised.value.code == AUTHOR_IDENTITY_MISSING
    assert raised.value.retryable is False
    assert raised.value.runtime_blocking is False
    assert raised.value.attempts == 1
    assert "card" not in page.clicks
    assert page.modal_id == ""
    visits = [
        line for line in lines_of(_capture)
        if line.get("kind") == "visit" and line.get("stage") == "note_detail"
    ]
    assert visits == []
    actions = [line for line in lines_of(_capture) if line.get("action") == "click_card"]
    assert actions == []


@pytest.mark.asyncio
async def test_visible_captcha_still_blocks_when_author_identity_is_missing(tmp_path):
    _capture, pages, page = harness(tmp_path)
    _arm_author(page)
    page.risk = {**page.risk, "captcha_visible": True}
    aweme = image_aweme()
    aweme["author"]["sec_uid"] = ""
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_from_search(aweme)
    assert raised.value.runtime_blocking is True
    assert raised.value.code == "captcha_detected"
    assert "card" not in page.clicks


@pytest.mark.asyncio
async def test_profile_business_error_fails_immediately_and_is_not_retried(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    capture, pages, page = harness(tmp_path)
    _arm_author(page)
    page.profiles = [(
        200,
        {"status_code": 2099, "status_msg": SECRET, "log_url": f"https://evil.example/{LEAK}"},
        _profile_url(SEC, extra=LEAK),
    )]
    started = time.perf_counter()
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_from_search(image_aweme())
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0
    assert raised.value.code == AUTHOR_PROFILE_ERROR
    assert raised.value.retryable is False
    assert raised.value.attempts == 1
    assert raised.value.evidence == {"status_code": 2099, "status_msg_present": True}
    assert page.clicks.count("card") == 1
    blob = json.dumps(raised.value.evidence, ensure_ascii=False) + str(raised.value)
    blob += json.dumps(lines_of(capture), ensure_ascii=False)
    assert SECRET not in blob
    assert LEAK not in blob
    assert "evil.example" not in blob
    assert SEC not in json.dumps(raised.value.evidence)


@pytest.mark.asyncio
async def test_unidentified_profile_error_uses_the_first_response(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    _capture, pages, page = harness(tmp_path)
    _arm_author(page)
    page.profiles = [(
        200,
        {"status_code": 7},
        "https://www.douyin.com/aweme/v1/web/user/profile/other/",
    )]
    started = time.perf_counter()
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_from_search(image_aweme())
    assert time.perf_counter() - started < 2.0
    assert raised.value.code == AUTHOR_PROFILE_ERROR
    assert raised.value.evidence == {"status_code": 7, "status_msg_present": False}
    assert raised.value.attempts == 1
    assert page.clicks.count("card") == 1


@pytest.mark.asyncio
async def test_another_authors_error_does_not_hide_the_matching_profile(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    _capture, pages, page = harness(tmp_path)
    _arm_author(page)
    page.profiles = [
        (200, {"status_code": 8, "status_msg": "其他账号"}, _profile_url(OTHER)),
        (200, profile_user(), _profile_url(SEC)),
    ]
    opened = await pages.open_from_search(image_aweme())
    assert opened["creator_profile"]["user"]["uid"] == UID
    assert page.clicks.count("card") == 1


@pytest.mark.asyncio
async def test_repeated_profile_business_errors_escalate_to_runtime(monkeypatch, tmp_path):
    """连续 3 个候选作者资料都是非 0 业务码：第 3 个停轮，不再当个别作者失败写进已处理表。"""
    _quiet(monkeypatch)
    _capture, pages, page = harness(tmp_path)
    for expected in (False, False, True):
        _arm_author(page)
        page.profiles = [(200, {"status_code": 2099}, _profile_url(SEC))]
        with pytest.raises(DouyinDetailFetchError) as raised:
            await pages.open_from_search(image_aweme())
        if expected:
            assert raised.value.code == AUTHOR_PROFILE_ERROR_REPEATED
            assert raised.value.runtime_blocking is True
        else:
            assert raised.value.code == AUTHOR_PROFILE_ERROR
            assert raised.value.runtime_blocking is False


@pytest.mark.asyncio
async def test_successful_profile_resets_the_profile_error_streak(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    _capture, pages, page = harness(tmp_path)
    pages._author_profile_error_streak = AUTHOR_PROFILE_ERROR_RUNTIME_STREAK - 1
    _arm_author(page)
    page.profiles = [(200, profile_user(), _profile_url(SEC))]
    await pages.open_from_search(image_aweme())
    assert pages._author_profile_error_streak == 0
    _arm_author(page)
    page.profiles = [(200, {"status_code": 2099}, _profile_url(SEC))]
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_from_search(image_aweme())
    assert raised.value.code == AUTHOR_PROFILE_ERROR


@pytest.mark.asyncio
async def test_verify_check_on_discovery_profile_is_runtime(monkeypatch, tmp_path):
    _quiet(monkeypatch)
    _capture, pages, page = harness(tmp_path)
    _arm_author(page)
    payload = profile_user()
    payload["search_nil_info"] = {"search_nil_type": "verify_check"}
    page.profiles = [(200, payload, _profile_url(SEC))]
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_from_search(image_aweme())
    assert raised.value.runtime_blocking is True
    assert raised.value.code == "captcha_detected"
    assert raised.value.retryable is False
    assert raised.value.attempts == 1
    assert page.clicks.count("card") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code"),
    [(401, "login_required"), (403, "blocked_or_forbidden"), (429, "rate_limited")],
)
async def test_profile_http_status_still_blocks_when_body_status_is_nonzero(
    monkeypatch, tmp_path, status, code,
):
    _quiet(monkeypatch)
    _capture, pages, page = harness(tmp_path)
    _arm_author(page)
    page.profiles = [(
        status,
        {"status_code": 2099, "status_msg": SECRET, "user": {"uid": UID, "sec_uid": SEC}},
        _profile_url(SEC, extra=LEAK),
    )]
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_from_search(image_aweme())
    assert raised.value.runtime_blocking is True
    assert raised.value.code == code
    assert raised.value.evidence == {}
    assert SECRET not in str(raised.value)


@pytest.mark.asyncio
async def test_missing_identity_is_skipped_without_a_stored_record(monkeypatch, tmp_path):
    bad = image_aweme("303", sec_uid="", uid="")
    good = image_aweme()
    page = _round_page(ROUND_KEYWORD, {
        "status_code": 0,
        "has_more": 0,
        "extra": {"logid": "round-log"},
        "data": [{"aweme_info": bad}, {"aweme_info": good}],
    })
    _arm_author(page)
    crawler, state_path, evidence, _calls = _prepare_round(monkeypatch, tmp_path, page)
    await crawler.start()

    records = _jsonl_records(tmp_path)
    assert [item.get("aweme_id") for item in records] == [AWEME]
    assert page.clicks.count("card") == 1
    skipped = _events(state_path, "candidate_skipped")
    assert skipped[0]["identity"] == "303"
    assert skipped[0]["error_code"] == AUTHOR_IDENTITY_MISSING
    assert skipped[0]["attempts"] == 1
    assert skipped[0]["retryable"] is False
    assert "evidence" not in skipped[0]
    stopped = _events(state_path, "adaptive_search_stopped")[-1]
    assert stopped["stop_reason"] == "source_exhausted"
    assert stopped["valid_new_count"] == 1
    assert "303" in stopped["candidate_identities"]
    assert AWEME in stopped["candidate_identities"]
    ledger = evidence.with_name(f"{evidence.stem}.content_visits.jsonl")
    lines = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert not [
        line for line in lines
        if line.get("kind") == "visit" and line.get("stage") == "note_detail" and line.get("subject_id") == "303"
    ]
    assert not [
        line for line in lines
        if line.get("action") == "click_card" and (line.get("target") or {}).get("aweme_id") == "303"
    ]
    forged = {
        "aweme_id": "303",
        "author_platform_id": UID,
        "content_visit_refs": {},
    }
    gate = validate_content_visits(
        [forged],
        [ledger],
        platform="douyin",
        mode="discovery",
        manifests=list((tmp_path / "out").rglob("image_manifest.jsonl")),
        stop_event=stopped,
    )
    assert gate["content_visit_ok"] is False


@pytest.mark.asyncio
async def test_profile_error_is_a_seen_candidate_and_later_note_continues(monkeypatch, tmp_path):
    bad = image_aweme("303")
    good = image_aweme("102")
    page = _round_page(ROUND_KEYWORD, {
        "status_code": 0,
        "has_more": 0,
        "extra": {"logid": "round-log"},
        "data": [{"aweme_info": bad}, {"aweme_info": good}],
    })
    _arm_author(page)
    page.cards.append({"kind": "card", "id": "303", "visible": True})
    page.cards.append({"kind": "card", "id": "102", "visible": True})

    class _Profiles:
        """第一条作者资料是错误答复，下一条改回成功，确认失败没有停轮。"""

        def __init__(self) -> None:
            self.calls = 0

        def __iter__(self):
            self.calls += 1
            if self.calls == 1:
                yield (
                    200,
                    {"status_code": 2099, "status_msg": SECRET},
                    _profile_url(SEC, extra=LEAK),
                )
            else:
                yield (200, profile_user(), _profile_url(SEC))

    page.profiles = _Profiles()
    crawler, state_path, evidence, _calls = _prepare_round(monkeypatch, tmp_path, page)
    await crawler.start()

    records = _jsonl_records(tmp_path)
    assert [item.get("aweme_id") for item in records] == ["102"]
    assert page.clicks.count("card") == 2
    skipped = [item for item in _events(state_path, "candidate_skipped") if item["identity"] == "303"]
    assert skipped[0]["error_code"] == AUTHOR_PROFILE_ERROR
    assert skipped[0]["attempts"] == 1
    assert skipped[0]["retryable"] is False
    assert skipped[0]["evidence"] == {"status_code": 2099, "status_msg_present": True}
    state_blob = state_path.read_text(encoding="utf-8")
    ledger_blob = evidence.with_name(f"{evidence.stem}.content_visits.jsonl").read_text(encoding="utf-8")
    assert SECRET not in state_blob
    assert LEAK not in state_blob
    assert SECRET not in ledger_blob
    assert LEAK not in ledger_blob
    stopped = _events(state_path, "adaptive_search_stopped")[-1]
    assert stopped["stop_reason"] == "source_exhausted"
    assert "303" in stopped["candidate_identities"]
