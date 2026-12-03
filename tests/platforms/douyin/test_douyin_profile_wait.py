"""#267：补缺链资料错误、资料请求失败、作品列表业务码不再等满超时。不访问平台、不启动浏览器。"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from trippostcollect.application.repair import (
    CONTENT_UNAVAILABLE_CODES_BY_PLATFORM,
    post_repair_pagination_evidence,
    write_douyin_fill_observations,
)
from trippostcollect.platforms.douyin.core import DouYinCrawler
from trippostcollect.platforms.douyin import detail_page
from trippostcollect.platforms.douyin.detail_page import (
    AUTHOR_DETERMINISTIC_CODES,
    AUTHOR_PROFILE_ERROR,
    AUTHOR_PROFILE_ERROR_REPEATED,
    AUTHOR_PROFILE_MISSING,
    DouyinDetailFetchError,
    FILL_TARGET_NOT_IN_POST_LIST,
)
from trippostcollect.platforms.douyin.models import PlatformRuntimeError

from .test_douyin_author_deterministic import (
    LEAK,
    OTHER,
    SECRET,
    _profile_url,
    _quiet,
)
from .test_douyin_fill_missing import (
    AWEME,
    NOTE,
    SEC,
    UID,
    _harness,
    _post_list,
    _profile,
)
from .test_douyin_l1 import _arm_author, harness, image_aweme, profile_user

AUTHOR_PROFILE_REQUEST_FAILED = "author_profile_request_failed"
PROFILE_URL = "https://www.douyin.com/aweme/v1/web/user/profile/other/?sec_user_id=target"


def test_request_failure_code_is_retryable_and_not_unavailable() -> None:
    assert detail_page.AUTHOR_PROFILE_REQUEST_FAILED == AUTHOR_PROFILE_REQUEST_FAILED
    unavailable = CONTENT_UNAVAILABLE_CODES_BY_PLATFORM["douyin"]
    assert AUTHOR_PROFILE_REQUEST_FAILED not in unavailable
    assert AUTHOR_PROFILE_ERROR not in unavailable
    assert AUTHOR_PROFILE_REQUEST_FAILED not in AUTHOR_DETERMINISTIC_CODES
    assert AUTHOR_PROFILE_MISSING not in AUTHOR_DETERMINISTIC_CODES


@pytest.mark.asyncio
async def test_discovery_profile_request_failure_is_retried_like_missing(monkeypatch, tmp_path):
    """失败先于成功资料到达。通道无法判断失败属于谁，只认点击后第一条，并且重开。"""

    _quiet(monkeypatch)
    _capture, pages, page = harness(tmp_path)
    _arm_author(page)
    page.profile_failures = [f"{PROFILE_URL}&trace={LEAK}"]
    page.profiles = [(200, profile_user(), _profile_url(SEC))]
    started = time.perf_counter()
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_from_search(image_aweme())
    assert time.perf_counter() - started < 2.0
    assert raised.value.code == AUTHOR_PROFILE_REQUEST_FAILED
    assert raised.value.retryable is False
    assert raised.value.runtime_blocking is False
    assert raised.value.attempts == 3
    assert raised.value.evidence == {}
    assert page.clicks.count("card") == 3
    blob = str(raised.value) + json.dumps(raised.value.evidence)
    assert LEAK not in blob
    assert "net::" not in blob


@pytest.mark.asyncio
async def test_repair_profile_business_error_fails_immediately(monkeypatch, tmp_path):
    pages, _ledger = _harness(tmp_path, monkeypatch)
    page = pages.search_page
    page.post_payload = _post_list(AWEME, target_index=0)
    page.links = [{"href": f"https://www.douyin.com/user/{SEC}", "visible": True}]
    page.profiles = [
        (
            200,
            {
                "status_code": 2099,
                "status_msg": SECRET,
                "log_url": f"https://evil.example/{LEAK}",
                "user": {"sec_uid": SEC, "uid": UID, "nickname": SECRET},
            },
            _profile_url(SEC, extra=LEAK),
        ),
        (200, _profile(SEC, text=""), _profile_url(SEC)),
    ]
    started = time.perf_counter()
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_note_for_fill(AWEME, need_author=True)
    assert time.perf_counter() - started < 2.0
    assert raised.value.code == AUTHOR_PROFILE_ERROR
    assert raised.value.retryable is False
    assert raised.value.runtime_blocking is False
    assert raised.value.evidence == {"status_code": 2099, "status_msg_present": True}
    blob = json.dumps(raised.value.evidence, ensure_ascii=False) + str(raised.value)
    assert SECRET not in blob
    assert LEAK not in blob
    assert UID not in json.dumps(raised.value.evidence)
    assert SEC not in json.dumps(raised.value.evidence)


@pytest.mark.asyncio
async def test_repair_ignores_another_authors_error_then_claims_the_target(monkeypatch, tmp_path):
    pages, _ledger = _harness(tmp_path, monkeypatch)
    page = pages.search_page
    page.post_payload = _post_list(AWEME, target_index=0)
    page.links = [{"href": f"https://www.douyin.com/user/{SEC}", "visible": True}]
    page.profiles = [
        (200, {"status_code": 8, "status_msg": "其他", "user": {"sec_uid": OTHER}}, _profile_url(OTHER)),
        (
            200,
            {"status_code": 2099, "user": {"sec_uid": SEC}},
            _profile_url(SEC),
        ),
    ]
    started = time.perf_counter()
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_note_for_fill(AWEME, need_author=True)
    assert time.perf_counter() - started < 2.0
    assert raised.value.code == AUTHOR_PROFILE_ERROR
    assert raised.value.evidence == {"status_code": 2099, "status_msg_present": False}


@pytest.mark.asyncio
async def test_repair_profile_request_failure_is_candidate_like_missing(monkeypatch, tmp_path):
    pages, _ledger = _harness(tmp_path, monkeypatch)
    page = pages.search_page
    page.post_payload = _post_list(AWEME, target_index=0)
    page.links = [{"href": f"https://www.douyin.com/user/{SEC}", "visible": True}]
    page.profile_failures = [f"{PROFILE_URL}&trace={LEAK}"]
    page.profiles = [(200, _profile(SEC, text="青岛创作者"), _profile_url(SEC))]
    started = time.perf_counter()
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_note_for_fill(AWEME, need_author=True)
    assert time.perf_counter() - started < 2.0
    assert raised.value.code == AUTHOR_PROFILE_REQUEST_FAILED
    assert raised.value.retryable is True
    assert raised.value.runtime_blocking is False
    assert raised.value.attempts == 1
    assert raised.value.evidence == {}
    assert LEAK not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "payload", "code"),
    [
        (401, {"status_code": 2099, "user": {"sec_uid": SEC}}, "login_required"),
        (403, {"status_code": 2099, "user": {"sec_uid": SEC}}, "blocked_or_forbidden"),
        (429, {"status_code": 2099, "user": {"sec_uid": SEC}}, "rate_limited"),
    ],
)
async def test_repair_profile_http_status_stays_runtime(monkeypatch, tmp_path, status, payload, code):
    pages, _ledger = _harness(tmp_path, monkeypatch)
    page = pages.search_page
    page.post_payload = _post_list(AWEME, target_index=0)
    page.links = [{"href": f"https://www.douyin.com/user/{SEC}", "visible": True}]
    page.profiles = [(status, payload, _profile_url(SEC))]
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_note_for_fill(AWEME, need_author=True)
    assert raised.value.runtime_blocking is True
    assert raised.value.code == code


@pytest.mark.asyncio
async def test_repair_verify_check_stays_runtime_when_business_code_is_nonzero(monkeypatch, tmp_path):
    pages, _ledger = _harness(tmp_path, monkeypatch)
    page = pages.search_page
    page.post_payload = _post_list(AWEME, target_index=0)
    page.links = [{"href": f"https://www.douyin.com/user/{SEC}", "visible": True}]
    page.profiles = [(
        200,
        {"status_code": 2099, "search_nil_info": {"search_nil_type": "verify_check"}, "user": {"sec_uid": SEC}},
        _profile_url(SEC),
    )]
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_note_for_fill(AWEME, need_author=True)
    assert raised.value.runtime_blocking is True
    assert raised.value.code == "captcha_detected"


@pytest.mark.asyncio
async def test_repair_profile_errors_stop_the_round_and_stay_out_of_unavailable(monkeypatch, tmp_path):
    pages, _ledger = _harness(tmp_path, monkeypatch)
    page = pages.search_page
    targets = ["7123456789012345601", "7123456789012345602", "7123456789012345603"]
    page.post_payload = _post_list(*targets)
    page.links = [{"href": f"https://www.douyin.com/user/{SEC}", "visible": True}]
    page.profiles = [
        (
            200,
            {
                "status_code": "2099",
                "status_msg": SECRET,
                "user": {"sec_uid": SEC, "uid": UID},
                "homepage": f"https://evil.example/{LEAK}",
            },
            _profile_url(SEC, extra=LEAK),
        ),
        (200, _profile(SEC, text=""), _profile_url(SEC)),
    ]
    path = tmp_path / "targets.json"
    path.write_text(json.dumps([
        {
            "platform_post_id": post_id,
            "detail_target": f"https://www.douyin.com/note/{post_id}",
            "missing_fields": ["author_verified"],
        }
        for post_id in targets
    ]), encoding="utf-8")
    monkeypatch.setenv("TRIPPOSTCOLLECT_DOUYIN_FILL_TARGETS", str(path))
    observations_path = tmp_path / "observations.json"
    outcomes_path = tmp_path / "outcomes.json"
    monkeypatch.setenv("TRIPPOSTCOLLECT_DOUYIN_FILL_OBSERVATIONS", str(observations_path))
    monkeypatch.setenv("TRIPPOSTCOLLECT_DOUYIN_REPAIR_OUTCOMES_PATH", str(outcomes_path))
    saved: list[list[dict]] = []
    crawler = DouYinCrawler.__new__(DouYinCrawler)
    crawler.detail_pages = pages
    crawler.ports = SimpleNamespace(write_fill_observations=saved.append)
    started = time.perf_counter()
    with pytest.raises(PlatformRuntimeError) as raised:
        await crawler.fill_missing()
    assert time.perf_counter() - started < 2.0
    assert raised.value.code == AUTHOR_PROFILE_ERROR_REPEATED
    assert page.gotos == [f"https://www.douyin.com/note/{post_id}" for post_id in targets]
    assert [item["error_code"] for item in saved[0]] == [AUTHOR_PROFILE_ERROR, AUTHOR_PROFILE_ERROR]
    assert saved[0][0]["kind"] == "candidate_failed"
    assert saved[0][0]["evidence"] == {"status_code": 2099, "status_msg_present": True}
    blob = json.dumps(saved[0], ensure_ascii=False)
    assert SECRET not in blob
    assert LEAK not in blob
    assert UID not in json.dumps(saved[0][0]["evidence"])
    write_douyin_fill_observations(saved[0])
    evidence = post_repair_pagination_evidence(
        [{"platform_post_id": post_id} for post_id in targets[:2]],
        platform="douyin",
        successful_identities=set(),
        target_outcomes=json.loads(outcomes_path.read_text(encoding="utf-8"))["outcomes"],
    )
    assert "unavailable_candidates" not in evidence
    by_id = {item["platform_post_id"]: item for item in evidence["skipped_candidate_failures"]}
    assert by_id[targets[0]]["error_code"] == AUTHOR_PROFILE_ERROR
    assert by_id[targets[0]]["evidence"] == {"status_code": 2099, "status_msg_present": True}
    assert by_id[targets[0]]["retryable"] is False
    assert by_id[targets[0]]["evidence_source"] == "douyin_fill"
    assert "http" not in json.dumps(evidence, ensure_ascii=False)


@pytest.mark.asyncio
async def test_successful_repair_profile_resets_the_streak(monkeypatch, tmp_path):
    pages, _ledger = _harness(tmp_path, monkeypatch)
    page = pages.search_page
    page.post_payload = _post_list(AWEME, target_index=0)
    page.links = [{"href": f"https://www.douyin.com/user/{SEC}", "visible": True}]
    page.profiles = [(200, {"status_code": 2099, "user": {"sec_uid": SEC}}, _profile_url(SEC))]
    with pytest.raises(DouyinDetailFetchError) as first:
        await pages.open_note_for_fill(AWEME, need_author=True)
    assert first.value.code == AUTHOR_PROFILE_ERROR
    page.profiles = [(200, _profile(SEC, text=""), _profile_url(SEC))]
    observed = await pages.open_note_for_fill(AWEME, need_author=True)
    assert observed.kind == "observed"
    assert pages._author_profile_error_streak == 0
    page.profiles = [(200, {"status_code": 7, "user": {"sec_uid": SEC}}, _profile_url(SEC))]
    with pytest.raises(DouyinDetailFetchError) as again:
        await pages.open_note_for_fill(AWEME, need_author=True)
    assert again.value.code == AUTHOR_PROFILE_ERROR
    assert again.value.runtime_blocking is False


@pytest.mark.asyncio
async def test_request_failure_does_not_reset_or_increment_the_profile_streak(monkeypatch, tmp_path):
    pages, _ledger = _harness(tmp_path, monkeypatch)
    pages._author_profile_error_streak = 2
    page = pages.search_page
    page.post_payload = _post_list(AWEME, target_index=0)
    page.links = [{"href": f"https://www.douyin.com/user/{SEC}", "visible": True}]
    page.profile_failures = [PROFILE_URL]
    with pytest.raises(DouyinDetailFetchError) as failed:
        await pages.open_note_for_fill(AWEME, need_author=True)
    assert failed.value.code == AUTHOR_PROFILE_REQUEST_FAILED
    assert pages._author_profile_error_streak == 2
    page.profile_failures = []
    page.profiles = [(200, {"status_code": 7, "user": {"sec_uid": SEC}}, _profile_url(SEC))]
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_note_for_fill(AWEME, need_author=True)
    assert raised.value.code == AUTHOR_PROFILE_ERROR_REPEATED
    assert raised.value.runtime_blocking is True


@pytest.mark.asyncio
async def test_post_list_business_miss_is_judged_without_waiting(monkeypatch, tmp_path):
    pages, _ledger = _harness(tmp_path, monkeypatch)
    page = pages.search_page
    page.post_payloads = [
        {"status_code": 5, "status_msg": SECRET, "aweme_list": [], "log_url": f"https://evil.example/{LEAK}"},
        _post_list(AWEME, target_index=0),
    ]
    started = time.perf_counter()
    observed = await pages.open_note_for_fill(AWEME, need_author=False)
    assert time.perf_counter() - started < 2.0
    assert observed.kind == "unavailable"
    assert observed.error_code == FILL_TARGET_NOT_IN_POST_LIST
    assert page.gotos == [NOTE]
    assert page.clicks == 0


@pytest.mark.asyncio
async def test_post_list_nonzero_still_uses_the_target_when_present(monkeypatch, tmp_path):
    pages, _ledger = _harness(tmp_path, monkeypatch)
    page = pages.search_page
    payload = _post_list(AWEME, target_index=0)
    payload["status_code"] = 5
    page.post_payload = payload
    observed = await pages.open_note_for_fill(AWEME, need_author=False)
    assert observed.kind == "observed"
    assert observed.content_detail_observed is True


@pytest.mark.asyncio
async def test_post_list_verify_check_stays_runtime(monkeypatch, tmp_path):
    pages, _ledger = _harness(tmp_path, monkeypatch)
    page = pages.search_page
    page.post_payload = {
        "status_code": 5,
        "search_nil_type": "verify_check",
        "aweme_list": [],
    }
    with pytest.raises(DouyinDetailFetchError) as raised:
        await pages.open_note_for_fill(AWEME, need_author=False)
    assert raised.value.runtime_blocking is True
    assert raised.value.code == "captcha_detected"
